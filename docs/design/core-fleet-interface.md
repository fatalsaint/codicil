# Design: Core/Fleet public interface and dependency contract (Phase 2)

Status: design deliverable, implemented on `phase5-policy-lifecycle` (validation green; see `docs/validation/PRE-CUTOVER-ACCEPTANCE.md`).
Depends on: ADR 0001 (invariants I1, I2, I10). Companions: `policy-authority.md`,
`knowledge-model.md`.

## 1. Package layout and import rules

```
lib/codic/          # Core: state, coordination, knowledge, policy, reads
lib/codic_fleet/    # Fleet: runner, backends, capacity, budgets, device exec
bin/                # codic (Core CLI), codic-fleet (Fleet CLI)
```

Mechanically enforced in CI (the dependency contract):

- L1: no module under `lib/codic/` imports `codic_fleet`.
- L2: no module under `lib/codic/` imports harness/execution modules
  (`backend`, `harness`, `agent_worker`) or `subprocess` at all. Core is
  deterministic state and queries; it launches nothing.
- L3: `codic_fleet` may import `codic` public API only (lint against a list of
  private modules); direct file access into `.codic` state by Fleet is
  forbidden: all writes go through Core transactions.
- L4: Core's test suite runs with Fleet absent from the import path.

## 2. Core public API (frozen surface, grouped)

`codic.controller.Controller` (each call: op_id, actor, single-writer
transaction):

- Tickets: `add_ticket`, `amend_ticket`, `hold`, `resume`, `cancel`,
  `requeue`, `prioritize`, `move` (legal transitions only).
- Work coordination: `claim`, `submit`, `heartbeat`, `attempt_fail`,
  `lease_reclaim`, `quarantine`, `checkpoint_record`, `note_add`.
- Recorded facts: `verdict_record`, `qualification_record`,
  `integration_record`, `check_record`, `scope_check_record`,
  `checkpoint_verify`, `gate_record`.
- Knowledge: `knowledge_add`, `knowledge_validate`, `knowledge_dispute`,
  `knowledge_supersede`, `knowledge_withdraw`, `knowledge_link`.
- Policy/authority: `policy_apply`, `policy_revoke`, `override_record`,
  `decision_resolve`.
- Reservations: `reserve`, `release`, `drain`, `resume_resource`,
  `resource_quarantine` (ledger only; no hooks, no execution).
- Proposals/planning state: `propose`, `needs_planning` (derived),
  `plan_trigger_recorded`.

Reads (pure functions of folded state): `state`, `board`, `status`,
`context` (see `context-reconstruction.md`), `knowledge_query`,
`knowledge_history`, `blockers`, `decisions`, `objectives`, `events`,
`doctor`, `reconcile_report` (classification of recorded intents; Fleet
supplies observed external facts, Core folds them).

Event schema: additive versioning; unknown-to-reader versions fail closed;
`SCHEMA_VERSION` bumps recorded in §migration doc.

## 3. Fleet consumption contract

- Fleet runs in-process against `codic.controller` (same host, same lock) or
  via the `codic` CLI for cross-process/cross-account cases. Both paths hit the
  same transactions; there is one implementation.
- Fleet acts with named actor identities (`fleet-runner`, `supervisor`,
  per-agent ids) holding the grants in `policy-authority.md` §3. Fleet records
  facts; it never edits state files and never derives truth from projections.
- Fleet owns: the tick loop, model selection, launching/rotating sessions,
  external reconciliation inputs, budgets, device hooks, the query socket.
- Fleet MUST NOT launch an agent when `codic context` returns
  `incomplete_context` (binding rule from `context-reconstruction.md` §6).
- Fleet restart and replacement must not reset consumed budgets, outstanding
  spend reservations, or unresolved external actions (ADR 0001 A.3): all such
  state is journal-derived, never process memory.

## 3a. Actor identity and the trust boundary (honest limitations)

- Target design: actor identity is established at launch, not asserted per
  call. Fleet requests an identity from Core at session launch; Core issues a
  per-session identity bound to the lease epoch, embedded in the
  controller-issued submission command. Agents carry it, they do not choose
  it.
- Current reality (V2 and Phase 3): `--actor`/`--role` CLI arguments are
  self-asserted. Any process that can invoke the CLI can claim any actor name.
  The real trust boundary is the operating-system account: the deploy guide
  already requires the controller's state directory to be private
  (`0700`, key `0600`), so an actor claim is only meaningful within a
  threat model where separate principals use separate OS accounts.
- Phase 3 preserves current behavior and documents this limitation honestly
  (guardrail). The launch-issued identity token lands with the policy phase
  (Phase 5), where authority grants become enforceable rather than nominal.
  Until then, no security claim is made for same-account actor separation.

## 3b. CLI composition seam (Phase 3)

The `codic` command surface stays identical during Phase 3 (behavior
preservation). Core's own CLI module registers only Core commands; Fleet
registers its commands onto the same parser through a thin composition shim
package outside both packages (`codicil_cli`), which is what the `codic`
console script invokes. Fleet-side read commands that still depend on
operational notes written by the runner (status, doctor, blockers, plan) are
temporarily registered Fleet-side through the shim; they move back to Core
when their fleet dependencies are removed (Phase 5/6). The shim is a
temporary compatibility seam with a named removal phase, not an extension
framework.

## 4. CLI split

- `codic`: init, ticket, claim, submit, heartbeat, checkpoint, note, verdict,
  approve, qualify-record, integrate-record, check-record, knowledge, context,
  board, status, objectives, blockers, decisions, decide, events, doctor,
  policy, law, plan, reserve/release, reconcile (report).
- `codic-fleet`: run, launch, rotate, reconcile (execute), resource (drain/
  resume execution), serve, budget, agents, watch.
- No `codic` verb imports Fleet code; no `codic-fleet` verb duplicates Core
  state logic.

## 5. Replaceability contract (I10, testable form)

No agent, model, session, harness, or Fleet process is authoritative:

- All durable coordination state (leases, ownership, facts, knowledge,
  checkpoints, notes, reservations, intents-as-recorded) lives in Core's
  journal.
- Killing any execution component at any point loses at most: unjournaled
  in-flight work of that component. Accepted knowledge, ownership integrity,
  and context reconstruction survive, because they are journal state.
- Session identity encodes the lease epoch; a replaced or zombie session cannot
  record facts into a newer assignment (fencing).
- Acceptance tests: kill matrix at every transition boundary (agent mid-note,
  agent post-submit pre-ack, Fleet mid-launch, Fleet mid-merge-record, both
  simultaneously) followed by `codic context` producing a complete mandatory
  bundle and a legal claim path forward.

## 6. Session recovery semantics

- Notes and checkpoints are journaled incrementally during a lease (§knowledge-
  model 9), so recovery never depends on graceful session termination.
- Recovery sequence after arbitrary death: Fleet restarts → Core reconcile
  classifies sessions/intents (busy/pending/expired/stale) → expired leases
  requeue with findings preserved → next claim's context bundle includes the
  last checkpoint and last notes → Fleet verifies checkpoint artifacts
  (`checkpoint_verify` fact) before resuming from a checkpoint; missing
  artifacts fence the checkpoint and fall back to the last journaled commit.
- Demonstration requirement (validation program): kill agent and Fleet
  together mid-session with no final note written; restart; show the successor
  session receives prior incremental notes/checkpoints and the ticket advances
  without manual repair.

## 7. Interface change process

- The §2 surface is frozen at Phase 2 review. Breaking changes require an ADR.
  Additive changes (new read functions, new optional args) require maintainer
  sign-off only.
- Fleet pins Core by repo revision during the same-repo period; the interface
  lint (L1-L4) runs on every commit.

## 8. Open questions for review

1. Does `reconcile_report` belong in Core (classification of recorded facts)
   with Fleet supplying observations, or should classification live entirely in
   Fleet? Proposal as written: Core classifies against journal state; Fleet
   supplies external observations as facts.
2. Whether `codic-fleet` should be a console script from day one or a
   `python -m codic_fleet` entry initially.
3. Actor identity provisioning: how Fleet maps harness sessions to Core actor
   ids (proposal: launch-time identity file written by Fleet, embedded in the
   submission command Core already issues).
