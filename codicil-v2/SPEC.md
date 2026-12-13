# Codicil V2 — specification

Status: proposed for maintainer review. This document defines the desired behavior, not a claim about features already present in Codicil. Command names and layouts are illustrative until reconciled with the repository. Develop on an isolated branch or checkout; do not migrate or interrupt an active V1 fleet.

## 1. Purpose

Codicil is a Herdr-first software development fleet manager. V2 replaces the permanent LLM orchestrator with a deterministic, restart-safe control plane. Specialized agents perform engineering work; software performs scheduling, admission, state transitions, dispatch, supervision and bookkeeping. The maintainer directs Codicil directly, rather than through an always-running agent.

The design goals are productive autonomous development, independent verification, short-lived agent contexts, readable durable state, resource safety, and minimal maintainer interruption. Preserve useful V1 contracts, roles, laws, evidence, worktree isolation, acceptance gates and Herdr integration where possible. Do not preserve a procedure merely because V1 used it.

### Non-goals

- No persistent LLM orchestrator, agent-to-agent dispatch chain, or requirement for a model to administer routine workflow.
- No database dependency in the initial V2 implementation; no distributed control plane, broker, external queue or service mesh.
- No project-specific assumptions about Ninox, Rust/HIP, GPU tests, or a particular model provider in the generic scheduler.
- No mandatory graphical web service, enterprise RBAC or new agent harness. Herdr remains the primary session integration; a local CLI is sufficient for the first usable release.
- No automatic modification of product requirements, acceptance thresholds, spending authority or safety laws by ordinary agents.

## 2. Roles and authority

| Role | Responsibility | Lifetime |
|---|---|---|
| Maintainer | Intent, laws, standing authority, exceptional decisions | Human |
| Bootstrap/planner | Translate SPEC/PLAN into objectives, dependency-linked contracts and proposed work scopes; revise plans when justified | One bounded task |
| Implementer | Pull eligible work, implement, test, submit commit and evidence | One attempt |
| Reviewer | Independently review the submitted revision and required evidence; return a structured verdict | One review |
| Architect | Resolve engineering ambiguities, propose contract and dependency amendments | On demand |
| Supervisor | Execute approved external/device windows, capture evidence, restore resources | Deterministic job runner |
| Approver | Independently assess required review, external-gate evidence and close-out readiness | One approval |
| Controller | Own state, schedule work, manage leases, launch/rotate agents and coordinate merge | Persistent software, no LLM |

Role configurations specify model/harness, capabilities, concurrency, cost class, resource dependencies, and independence rules. A model identity includes provider/family and configured variant. Enforce reviewer independence according to the project's configured policy; don't silently substitute the implementer's model family or an unauthorized paid fallback. If independence cannot be met, hold the review with a precise reason. Roles and providers are configurable, not hardcoded.

Agents may recommend amendments and request resources; only the controller commits state transitions. A bootstrap agent proposes a plan and then exits. Planning approval may be delegated within explicit authority; fundamental scope or law changes remain reserved to the maintainer. No worker launches or manages its successor. The controller reacts to the worker's submitted outcome.

## 3. Maintainer experience

The CLI is the canonical command interface. A later TUI provides the same operations and a live projection; no separate authority or state. Herdr provides panes, agent observation, interactive troubleshooting and session launching. A maintainer can use commands without starting a model.

Required capabilities (illustrative CLI syntax, reconcile with existing commands):

| Operation | Example |
|---|---|
| Initialize from project documents | `codic init` / `codic plan --from SPEC.md --from PLAN.md` |
| Start, pause admission, resume, drain or stop fleet | `codic start`, `codic pause`, `codic resume`, `codic drain`, `codic stop` |
| Inspect status, ready queue, blocked reasons, evidence, resource use | `codic status`, `codic board`, `codic ticket show 42`, `codic resources` |
| Prioritize, set capability tier or create work | `codic ticket prioritize 42 high`, `codic ticket profile 42 deep`, `codic ticket add ...` |
| Provide a versioned ticket amendment | `codic ticket amend 42 --file amendment.md` |
| Requeue, hold or cancel work with reason | `codic ticket requeue 42 --reason ...`, `codic ticket hold 42`, `codic ticket cancel 42` |
| View and resolve exceptional decisions | `codic decisions`, `codic decide <id> ...` |
| Inspect and change policy | `codic law list`, `codic law explain <id>`, `codic law validate <file>`, `codic law apply <file>` |
| Set standing resource/spend authority | `codic policy validate`, `codic policy apply ...` |
| Audit/recover | `codic events`, `codic doctor`, `codic reconcile` |

Every write command validates authority, current revision, relevant laws, and lifecycle preconditions; return a clear result or actionable rejection. Mutations require reasons where they change intent or override a hold. A held ticket advances through no stage: the runner dispatches no reviewer, approver or integration work for it, and no in-flight integration continues, until it is resumed; its lease and already-submitted evidence still settle. A manual override must be recorded and cannot silently fabricate acceptance evidence. `pause` prevents new claims without corrupting running work; `drain` waits for safe completion; emergency stop prevents further execution and fences affected work. Resource restoration is still mandatory.

TUI, when implemented: objective progress, ready/review/approval queues, active workers, leases and resource windows, recent events, blocked reasons, actionable decisions and Herdr jump-to-session. Allow editing a ticket or law in a normal editor, show a diff and validation result before applying. Do not require a TUI to launch V2.

## 4. Laws, policy and evidence

Keep laws and engineering standards human-readable, version-controlled and addressable by stable ID. Separate current policy from historical decisions. A law may have a structured enforcement declaration and a prose rationale. Use an allowlisted schema, not executable arbitrary shell code or a general-purpose policy language.

Three classes:

- **Mechanical:** controller or job runner enforces a typed invariant, e.g. exclusive resource ownership, scope conflicts, reviewer independence, container gates, allowed role transitions, maximum attempts. Fail closed when an enforcement rule cannot be resolved. Prose alone does not mechanically enforce a rule.
- **Judgment:** applicable requirements appear in the ticket and review context, e.g. DRY, correctness, maintainability or model fidelity. Reviewer cites evidence and law IDs. Software records and enforces the presence of required verdicts, not the truth of subjective judgments.
- **Authority:** maintainer sets standing grants and prohibitions, e.g. allowed spend classes, routine external windows, in-scope replanning. Default deny for missing privileged grants. Agents cannot grant themselves authority.

Illustrative law document:

```yaml
---
id: GPU-001
revision: 1
kind: mechanical
scope: project
enforcement:
  rule: exclusive_resource
  resource: gpu:0
---
Only one approved validation job may own gpu:0 at a time.
A resident inference service must be drained and restored using its configured lifecycle.
```

```yaml
---
id: ENG-004
revision: 1
kind: judgment
scope: implementation
review_required: true
---
Prefer reusable, maintainable implementations. Specialized paths are allowed when justified by measured performance or a clear architectural need. Reviewers must cite concrete evidence for violations.
```

```yaml
---
id: AUTH-003
revision: 1
kind: authority
scope: project
enforcement:
  rule: spending_class
  allowed: [local, prepaid]
---
Do not escalate to an additionally metered provider without explicit maintainer authorization.
```

These are proposed schema examples. The implementation must specify supported keys and their semantics, validate them and reject unknown enforcement rules. Do not claim YAML prose is an executable sandbox. External side effects are controlled by authorized commands, scoped credentials, isolation and resource gates; agents with unrestricted host shell privileges cannot be fully contained by a policy file alone.

Law lifecycle: draft in editor → validate schema and conflicts → show impact/diff → maintainer applies → record immutable law revision/effective event → recompute eligibility and notify affected jobs. Define deny precedence and reject ambiguous grants; ordinary ticket contracts cannot override laws. A running attempt and review record the policy and contract revisions they used. A changed relevant law invalidates old authority for new actions; the controller must re-evaluate before submission, window execution, approval or merge and pause/requeue/review affected work if necessary. Emergency prohibitions stop new actions immediately and cancel or safely drain existing jobs where feasible. Unrelated law changes should not invalidate all work. Rollback is a new audited revision, not erasing history.

## 5. Text-first durable state (no database initially)

Retain Markdown + front matter for ticket contracts, objectives and readable projections. Use one authoritative writer per project. All operational mutations go through the controller; direct edits to generated ticket state or board files are not accepted as transitions. Maintainer changes to source contracts and laws use explicit import/apply commands. Agents read files freely and submit proposed edits or evidence.

Use a small durable event journal as the authoritative operational state, not an independent set of editable status fields. A committed event includes all logical updates for that transition, e.g. ticket status, lease, resource reservation, review record and outgoing job intent. Front matter is a regenerated projection of journal state, while immutable/versioned contract content is stored separately and referenced by identity. Keep existing layout/commands where feasible; this is an illustrative layout:

```text
.codic/
  laws/                     # versioned readable policy documents
  contracts/                # ticket contract revisions
  state/
    events/                 # ordered immutable transition records
    tickets/                # Markdown + front matter projections
    BOARD.md                # generated board
    evidence/               # immutable attempt evidence or manifests
    snapshots/              # optional rebuild checkpoints, not authority
```

One possible journal uses immutable sequence-numbered JSON event files (stdlib or existing serializer); Markdown front matter is also viable if serialization is deterministic. The journal is an application-specific transition log, not a general database. Use a process-lifetime exclusive lock on supported local filesystems, serialize commands, validate against in-memory state, write a unique temp file in the same filesystem, flush it, atomically rename it to the final sequence path, and flush the directory before acknowledging durable success. Specify supported filesystem/platform semantics, test interruption behavior, and reject multiple controllers. Do not promise equivalent durability on NFS or arbitrary network filesystems. Never overwrite an existing committed event. The controller rebuilds indexes/projections by ordered replay, validates sequence/integrity and fails closed on committed-record corruption; temporary files are not events. An optional snapshot is a rebuild optimization only. Avoid maintaining several competing authoritative stores.

Use stable operation IDs for retries and deduplication; a repeated command returns the prior result, not a second transition. A monotonic assignment epoch/fencing token prevents expired workers submitting into current tickets. Contract and evidence manifests are immutable and verified by digest before a transition references them. Rebuild the board from the journal; never infer truth from its directory location or mtime.

External actions (Herdr launch, Git merge, remote device windows) cannot be atomic with file writes. Persist job intent before execution, use stable job IDs, reconcile actual outcomes after restart and record observed results. Do not blindly rerun an uncertain destructive or external operation. A stale lease does not prove the old process is stopped: revoke access where possible, terminate/reconcile the old job, quarantine its worktree and keep contested resources reserved until safe. No automatic reuse of an uncertain GPU lease. A database might later simplify transactions, indexing and multi-writer use, but is not required for this single-writer design. Introduce one only by a separate, evidence-backed architecture decision.

## 6. Scheduling and ticket lifecycle

Maintain dependency DAG, priorities, role capabilities, active assignments, resource reservations and scope locks in memory. Validate missing dependencies and cycles at plan/amend time. Ready work is dependency-satisfied, contract-valid, policy-authorized and compatible with available resources and worker capabilities. Rank by effective priority (declared priority or the highest priority of any unfinished transitive dependent), then FIFO age; priority never makes blocked work eligible. Priority classes are configurable named integers with `normal` as the default. The same order applies to implementation, review, approval and integration assignment, but priority changes are non-preemptive. Implementers may choose among eligible tickets or claim the recommended one. Eligibility is rechecked on atomic claim. Reserve the necessary resources and write scopes in the same logical transition. A declared contract scope binds nothing before claim: it becomes a reservation in that atomic transition, where overlapping claims are settled deterministically - the first claim wins, the rest stay proposed with the holder named and are reconsidered automatically when it releases (#259). Parallel scopes may overlap only under an explicitly supported coordination policy; serialize integration of shared manifests/lockfiles.

Task-specific model capability selection uses execution profiles: named, maintainer-configurable model eligibility AND preference lists for the implementation, review and approval stages, configured in `capacity.toml` and independent of scheduling priority. A ticket declares one profile at creation (default `standard`); the planner assigns it from technical complexity, correctness risk and required expertise, and a maintainer may amend it prospectively. The controller mechanically enforces eligibility at every stage (claim, reviewer/approver launch, verdict, approval): a model outside the ticket's effective profile is refused, and when no profile-eligible model is usable the work holds — it is never silently downgraded. Profiles can only narrow role configuration, never widen it. Optional bounded escalation upgrades a ticket one step along a profile's `escalate_to` chain only after substantive failures (authoritative rejects; work-product attempt failures such as no changes or write-scope violations), at most `max_escalations` times per ticket; provider errors, quota exhaustion and infrastructure failures never escalate. Profile changes and escalations are journaled with cause and reason and are non-preemptive. Declared and effective profiles appear in ticket, board and status output. A profile never overrides dependencies, resource restrictions, independence, policy or spending authority.

Lifecycle (canonical, always enabled — no approval/merge bypass modes):

```text
proposed -> implementing -> review_ready -> approval_ready -> merge_ready -> merging -> done
  review reject    -> proposed   (rejected commit + structured findings preserved)
  approval reject  -> proposed   (findings preserved)
  merge / integration fail -> proposed   (findings preserved; rebase and retry)
  blocked -> proposed when prerequisites resolve
  ambiguous / repeated failure -> needs_decision (M4) or architect/planner task (M5)
  window_ready -> validating (external qualification) is layered in M3
```

`review_ready` means submitted and awaiting review; an in-flight review session is
external state, not a distinct ticket stage (avoiding an ambiguous "reviewing"
state that cannot be reconciled if the reviewer dies). Review acceptance moves
the ticket to `approval_ready`; final approval is a separate, independent gate
that moves it to `merge_ready`. Persisting merge intent moves it to `merging`;
only a verified integration moves it to `done`. Review acceptance and final
approval are therefore always distinguishable.

A decision binds its exact revision (ticket, commit, evidence digest); once recorded, that key is spent. A rejected revision therefore cannot be resubmitted - same commit, new or unchanged evidence - the controller refuses it, because new evidence cannot change a verdict about code; the repair must change the commit. The narrow exception (#252): when the newest rejection of that revision was EVIDENCE-BASED - its findings reference the bundle the verdict bound to, by digest or in evidence terms - the same-commit resubmission passes iff the submitted evidence digest is new, re-binding the verdict to (commit, new evidence); a code-based rejection still requires a new commit. A marker journaled before bundle tagging opens the door only on the stricter #255 text: findings citing a hex digest or a strong evidence phrase, and a submission digest differing from the recorded one. A revision whose decision is already journalled is never re-dispatched: the recorded decision replays under a distinct replay op id, so no reviewer is ever launched against a submission it cannot make (#154).

Distinct states may be represented differently in existing CLI. The semantics matter. `done` means the approved revision has been integrated and required gates passed, not merely that code exists. Distinguish implementation-complete, reviewed, externally qualified and release-qualified. A ticket may explicitly defer qualification to a linked ticket if the contract permits; the controller must not represent deferred validation as passed.

On claim, pin contract/law revisions, base commit, worktree identity, worker identity, lease epoch, the selected model/provider, reserved resources and required gates. On submission, record the immutable commit and a content-addressed evidence digest; release the worker slot and queue the next role automatically. On rejection, retain the rejected commit and structured findings (severity, witness, reproduction, expected fix); requeue using a new attempt, preserving useful work. Do not force a fresh rewrite. Rotate the agent after its bounded task, not after every tool call. Fresh contexts contain the applicable laws, role skill, contract, relevant source and prior findings, not the entire fleet history. If context exhaustion occurs before submission, checkpoint and rotate safely; an incomplete attempt is not accepted.

Review and approval are bound to the exact submitted commit, the contract identity and the evidence digest. A rebase, amend or merge changes the candidate tree and invalidates any verdict bound to a superseded commit or contract; the controller re-checks the binding at approval and merge and refuses to advance on a stale verdict. Serialize integration on a merge lock; no agent pushes directly to the protected integration branch. Only the deterministic controller performs integration: construct a tentative merge from the actual target HEAD in an isolated checkout, run project-configured integration gates against the merged tree, and publish only after gates pass and the target HEAD is confirmed unchanged, using a compare-and-swap update. A HEAD change during verification invalidates the tentative result and re-evaluation; failed gates and conflicts leave the target unchanged and are recorded as durable evidence through the repair lifecycle. Persist merge intent before the Git operation and reconcile an interrupted merge against actual Git history, never an assumption. Preserve independent review, gate immutability, holdouts and provenance. Do not let implementers mark their own work done.

## 7. Resource and worker lifecycle management

The controller owns a pool of fungible worker slots and Herdr launch/rotation/reconciliation, not a prompt loop and not fixed per-role agent seats. A worker slot is generic execution capacity that never permanently belongs to a role; the runner decides which role needs capacity, launches an appropriate fresh session through Herdr, and reclaims the slot on completion, failure or safe cancellation. Agent outputs must be validated structured commands/verdicts, not interpreted from terminal chatter alone. Use heartbeat/lease deadlines and stable external session IDs; a stable session identity must encode the assignment epoch so terminating a stale session can never touch a newer assignment.

Completion is lifecycle-reconciled, not artifact-polled. A stage is complete only when its journal transition lands (`submit`, `verdict`, `approve`, `accept`); agent prompts embed the controller-issued submission command with identity and op-id fixed so the agent never determines an authoritative output destination, and markers or chat output can never record a verdict. The runner actively reads the harness's own agent lifecycle (working, idle, blocked, done, gone) for every owned session each tick: activity resets the idle window; awaiting-input and unclassifiable states are never auto-answered; a settled session without a submission receives one bounded correction request after a configurable grace, then the attempt is fenced through the existing repair/requeue path; an unexpected process exit is fenced promptly. A missing submission is a protocol failure, never an engineering rejection and never a capability escalation. Lease expiry remains the fallback, not the primary detection. Sessions not owned by the controller are never observed or touched.

Concurrency limits are represented independently and are all derived from durable journal state (active leases), never from in-memory counters, so a restart recomputes usage and a failed or uncertain launch cannot leak capacity or create duplicate ownership:

- a global concurrent worker limit;
- optional per-role concurrency limits and reserved capacity (capacity guaranteed to a role that other roles may not consume);
- per-model concurrency limits;
- shared provider/account concurrency limits (several models on one account share a ceiling).

Each role has a configurable ordered list of eligible models. The runner selects the first eligible model that satisfies every applicable concurrency limit, the reviewer/approval independence rule, and spending authorization; it never auto-escalates to an unauthorized paid model. Independence is enforced mechanically, in this precedence: an agent may never review or approve its own work (identity is the agent id, falling back to the session id, and a review/approval bound to the implementer's identity is refused); an explicit authorized pairing of implementer and reviewer/approver model identities permits the review even when the families match; otherwise, when strict model-family separation is enabled, a reviewer's or approver's family must differ from the implementer's (and, for approval, the reviewer's). Model ancestry is never inferred — an explicit pairing is authoritative and no hidden ancestry is required when one exists. If no independent model has capacity, the review/approval is held with a precise reason rather than run non-independently.

Provider availability, quota state and spending authorization are tracked separately from concurrency and gate model eligibility without being conflated with it. A provider that is unavailable or exhausted blocks its models; spending authorization gates paid models independently. A quota that cannot be measured reliably is recorded as unknown — never a fabricated balance, and never a claim to enforce a provider limit the provider does not expose. Provider quota observation and monetary accounting land in the policy milestones (M4/M8); the worker-pool concurrency controls are implemented first with deterministic mock workers.

A configured `architect` role adds a qualification stage over proposed work. The runner dispatches it strictly last in each cycle, after implementation, review, approval, acceptance and integration have claimed their slots, so architect work only ever fills otherwise-idle capacity; one ticket per run, and the session ends when that ticket is qualified. The deliverable is an explicit outcome - `qualified`, `self_sufficient`, `blocked_dependency`, `blocked_reservation`, `research_required`, `contract_correction` or `maintainer_decision` - bound to the contract digest and the source revision investigated, backed by read-only investigation of the repository: relevant interfaces, reusable mechanisms, complete initial write scope, conflicting reservations, dependencies, gates, acceptance feasibility, required environments, invariants and risks. While the requirement is enabled (architect configured and `[qualification] required` not disabled), only `qualified`/`self_sufficient` admit implementation claims; blocked outcomes are visible refusals a maintainer can override per contract revision, and amendments void both qualification and override. Qualification revalidates when the contract changes or the source moves through the ticket's scope - never for unrelated commits - and blocked outcomes re-queue when their condition verifiably clears. The architect may propose dependency changes, scope corrections and research tickets through the validated proposal paths under standing authority; it never rewrites a contract silently and never weakens acceptance. Without architect models the stage is a no-op and the gate is inert, and bounded qualification failures never stall the ticket.

Jobs declare resource dependencies (source scopes, Git integration, compute devices, remote hosts, local inference services, build capacity); the entire required set is reserved atomically with the claim, or the work waits. Model-provider outage or rate limit blocks dependent work and triggers bounded retry or an explicitly authorized fallback, never uncontrolled spending. Prevent deadlocks and use bounded waits. All reservations are recoverable from the journal: an active lease holds its slot and resources until it is released by submit, failure, cancellation or lease expiry.

Device example: a configured inference service owns a GPU and supports some worker roles. Before a validation window, stop admitting affected work, drain/checkpoint affected workers, reserve the device under an approved bounded plan, stop the service, execute commands with timeouts, capture evidence, restore the service and verify readiness before releasing the lease. Unrelated workers continue. The supervisor runner must operate independently of all models that depend on the service. Failure/timeout/cancellation also invokes restoration. Controller restart reconciles the detached job and resource ownership; if restoration cannot be verified, quarantine the resource and raise one actionable incident. Do not implement GPU-specific policy in the generic ticket scheduler.

## 8. Progress, budgets and adaptive planning

Replace lifetime dispatch ceilings with explicit concurrency, per-attempt deadline, bounded unsuccessful repair cycles, monetary authorization, provider quota and objective progress policies. Successful delivery must not consume a lifetime allowance that repeatedly stops the fleet. Configure escalation thresholds; distinguish repeat of the same failure from meaningful new evidence. Count actual spending or conservatively reserve authorized spend; unknown paid classification must not silently become free. No automatic metered escalation. Spend caps make paid authority per-assignment: a cap scoped to ticket/profile/model bounds a window's spend, admission reserves the estimate against the remaining budget, actual cost is recorded from the harness, and exhaustion acts by policy (stop the agent and fence the attempt, quarantine for a maintainer, or refuse only the next admission).

Objective advancement is derived from accepted and integrated evidence associated with that objective (or explicit independently accepted milestone criteria). Do not rely on a reviewer remembering a flag. Record a reason and evidence identity; count each advancement once. Active implementation can be displayed separately from verified progress. Stagnation alerts are deduplicated, recalculated when state changes and automatically resolved when their conditions cease. Never close an objective merely to dismiss an alert.

Done tickets are not milestone acceptance. A milestone that declares acceptance is met only by an acceptance gate accepted at the current scope: the controller runs the pinned commands in a detached, optionally resource-bound window at the exact integrated revision, records the evidence, and a temporary integrator inspects that same immutable checkout and decides. Long acceptance and integration gates never block unrelated scheduling. The scope digest binds the SPEC contents, acceptance commands, ticket contracts and dependency acceptance identities. A project objective depends on accepted milestones and is assessed against the original specification plus end-to-end evidence. Gates are created only at boundaries, never per ticket; a failed gate cancels, corrective work goes through the existing proposal/authority path, and the same scope is not re-assessed in a loop. Acceptance criteria are independent of the associated ticket completion count. No persistent architect or orchestrator is introduced.

Human decisions are distinct from operational state. A condition the planner, integrator, controller or an authorized fallback can resolve is not escalated. Actionable human decisions carry a stable identity, severity, creation time, reason, affected tickets/resources, evidence and resolution actions; they are journaled when opened and resolved. Maintainer decisions and the underlying actions are auditable. Optional notification hooks may receive structured new-decision, critical-resource and project-completion events through a bounded, detached, restart-deduplicated command; notification failure never stops engineering work because unrelated work continues while a decision remains open.

Invoke a short-lived architect when a contract is ambiguous, repeated failures reveal a technical blocker, or a proposed interface change spans workstreams. Invoke a short-lived planner when a dependency or architectural premise changes, or no eligible work remains while objectives are unmet. Check whether the fleet is genuinely blocked before planning: resource waits and active work are not exhaustion. Proposals are validated for scope, DAG, write conflicts and policy; in-scope changes may be automatically accepted under standing authority, out-of-scope changes go to the maintainer. Preserve the original contract and rationale. Do not generate planning tickets for routine repairs. Avoid repeated planner loops without new evidence.

## 9. Reliability and security requirements

- Single-writer authority; competing claims, duplicate submissions, stale attempts and duplicate launches cannot produce two valid owners or two accepted results.
- Persist intent before external action; recover from process death at every transition boundary; detect uncertain external state and fail closed.
- All routine actions auditable by actor, role, command/event ID, ticket/attempt, relevant policy, timestamps and evidence identities. Secrets must not be recorded in logs or prompts.
- Enforce configured write scopes through isolated worktrees, protected merge interfaces and appropriate execution controls; scan actual changed paths before merge. A stale worker cannot publish to main.
- Gate execution uses pinned commands, environment and artifact identities; evidence must be attributable to the reviewed commit. Agents may not weaken gates, edit protected holdouts or self-authorize external jobs.
- Use existing dependencies and standard library where practical. Do not hand-roll generic infrastructure merely to satisfy an arbitrary zero-dependency rule. No new database dependency for initial V2.
- Keep code simple, DRY, tested and documented. Do not turn this specification into a general workflow engine or policy language.

## 10. Delivery plan and acceptance

Inspect the actual repository first, map reuse and gaps, then implement in small vertical slices. Keep the old active fleet untouched. Use repository engineering and test conventions, and respect its actual toolchain. No commands in this spec are assumed to already exist.

| Milestone | Demonstrable result |
|---|---|
| M0: State and CLI | Existing or new text-first state replay, single-writer locking, atomic claims, structured commands, dependency eligibility; no LLM required |
| M1: Worker lifecycle | Dynamic generic worker pool (fungible slots; global/role/model/provider concurrency limits derived from the journal), Herdr integration, pull-based atomic fenced claims, leases, checkpoints, automatic rotation; restart reconciliation |
| M2: Verification and integration | Canonical lifecycle review_ready→approval_ready→merge_ready→merging→done; verdicts bound to commit+contract+evidence; mechanical reviewer/approver model-family independence; stale-verdict invalidation; serialized tentative merge from the actual target HEAD in an isolated checkout; project-configured integration gates run against the merged tree; compare-and-swap publish only after gates and an unchanged HEAD; conflicts/gate failures as durable repair evidence; intent-before-git and Git-verified completion |
| M3: Resources | Generic external-resource ledger: exclusive and capacity-limited resources, atomic dependency-closed reservations, drain/admission suspension, configurable pre-exec/restore/health hooks run by a detached bounded supervisor, independent recovery deadlines, fencing during restoration, crash reconciliation with uncertain-state quarantine, release only after verified restoration, unrelated work continues; refined reviewer independence (explicit pairings, optional strict family separation, self-review prohibition) |
| M4: Maintainer laws and policy | Validated mechanical laws with immutable revision audit; standing authority (spend classes, in-scope auto-amend) so routine in-scope work is never re-asked; monetary budget separate from concurrency/quota with unknown cost never free; bounded unsuccessful-repair limit (not a lifetime dispatch ceiling); idempotent objective advancement from accepted+integrated work with deduplicated stagnation; validated amendments that invalidate verdicts bound to a superseded contract; maintainer prioritization/pause/resume/drain; specific deduplicated blocker reporting; no LLM interprets a mechanical law |
| M5: Bootstrap and adaptation | Bounded planning/architecture via validated proposals (the controller runs no model): atomic proposal application with dependency-existence, acyclicity and write-scope-conflict validation; in-scope proposals auto-accepted under standing authority, out-of-scope routed to the maintainer; amendments via proposal invalidate bound verdicts; loop-guarded exhaustion trigger that fires once per distinct unmet state (resource waits and active work are never exhaustion) |
| M6: Usability and migration | Operator runbook (OPERATIONS.md); `codic doctor` as a one-shot recovery report (drift, blockers, objectives, planning, quarantined resources); explicit reversible V1→V2 migration as a dry-run + maintainer apply (never auto-imports live state, finished work skipped, satisfied/dangling deps reported, idempotent re-run); a deterministic disposable-project pilot exercising objectives, amendment invalidation, standing-authority proposals, the planning loop guard and migration |
| M7: Project cohesion | Milestone and project acceptance gates derived from objectives; controller-run acceptance commands against the integrated repository; temporary independent integrator assessment at boundaries only; project gate depends on accepted milestones and the original SPEC; failed gates produce corrective proposals through standing authority and do not re-assess the same scope; ticket-count completion never implies acceptance |

First vertical demonstration (M0–M2): seed a small dependency graph of roughly ten tickets in a disposable repository, three implementer slots, independent review/approval, and deterministic mock workers initially. Complete real commits without an LLM orchestrator; exercise rejection and repair, dependency ordering, conflicting scopes, lease expiry, controller restart, duplicate commands, stale submissions and merge failure. Then demonstrate Herdr with actual authorized agents. Do not require the optional TUI or GPU integration for this proof.

Required later acceptance: kill controller before/after journal commit and before/after external job launch; restore from text state; verify no duplicate ownership, merge or resource use; inject incomplete event writes, corrupted records, worker death, review rejection, cancellation, quota exhaustion, policy update during work, device-job failure and restoration failure. Verify ordinary success paths need no maintainer interaction, and exceptional asks are specific and deduplicated. Show how to author a law and observe its enforcement. Capture evidence, not just passing ticket counts. Run migration as a separate explicit maintainer operation, retaining a backup and rollback path; never import live V1 state automatically.
