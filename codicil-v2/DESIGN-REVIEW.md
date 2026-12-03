# Codicil V2 — design review

Status: architecture assessment of the proposed V2 (`codicil-v2/SPEC.md`,
`codicil-v2/BOOT.md`) against the actual V1 repository. Written on branch
`v2`. V1 is preserved on branch `main`, tag `v0.9.1`, and `origin/main`.
This is a review, not a claim that any V2 capability exists yet.

## Verdict

The design is sound and well-motivated by V1's own incident history. The two
headline moves each independently delete a whole class of bugs that V1 has
been patching repeatedly.

1. Kill the persistent LLM orchestrator. V1's epoch machinery (#67, #68,
   #84), the watchdog, fencing-on-expiry, and the "state is files, not
   memory" handoffs exist only because a long-lived model holds state in its
   context and rots. Remove the orchestrator and that subsystem becomes
   moot. This is the strongest argument for V2.
2. Make an event journal the truth; front matter becomes a projection. V1's
   truth is "which queue directory holds the file, plus its front-matter
   fields." The recurring V1 defects are all non-atomic transitions or
   truth-in-the-wrong-place: #102 (verdict written before the advance was
   validated), #103 (concurrent ledger appends minted the same id), #106
   (delivery treated as acknowledgment), the package-burn hotfix
   (check-then-mutate on the budget), and the I14 verdict-pin voiding
   incidents. A single-writer append-only journal with idempotent
   transitions is the structural fix, not another band-aid.

The reuse posture is correct. V1 already ships `atomic_write`
(temp + fsync + rename), flock `state_lock`, `sha256_file`, a prefix hash
chain, a strict front-matter parser, `contract_sha`, and the Herdr backend.
The journal is built from primitives already proven here, so M0 is small.

## Strongest parts

- Deterministic control plane with pull-based claims and a fencing epoch
  makes the concurrency bug class tractable because there is one writer.
- Fail-closed on any mechanical law that cannot be enforced.
- Scope discipline: no database, no policy DSL, no web dashboard, no
  distributed system, no project-specific assumptions in the generic
  scheduler. The spec repeatedly says "do not build the generic thing."
- Replacing lifetime dispatch ceilings (V1's burn budget) with concurrency,
  per-attempt deadline, bounded repair cycles, and spend policy. The burn
  hotfix is the symptom of the lifetime-ceiling design being wrong.

## Four things to force before coding

These are directionally right in the spec but under-specified, and they are
the difference between "idempotent" and "not".

1. Event / reducer / projection contract. "Immutable JSON events, atomic
   rename" is the storage layer. The hard part is the reducer (journal to
   current state) and projection regeneration. Decide whether an event is a
   single atomic transition or a compound one (status + lease + resource +
   review + job intent). Recommendation: one event is one atomic transition
   carrying an op-id, never partially applied. Replay must be byte
   deterministic, so event content cannot embed wall-clock the way V1's
   `now_utc()` does; timestamps are observed metadata, not state. Pin the
   event schema as a versioned typed record first.

2. Idempotency op-id derivation. "Repeated command returns the prior
   result" only holds if the op-id is derived from intent, for example
   `hash(actor, command, ticket, attempt, args)`, not a per-invocation UUID.
   A UUID retry after a crash mints a new id and double-applies. Store the
   op-id to result map in the journal itself.

3. External-action reconciler is the product, not a bullet. Herdr launch,
   git merge, and GPU drain cannot be atomic with a file write. "Persist
   intent, reconcile after restart, quarantine if uncertain" requires a
   startup reconciler that classifies every external resource as
   known-safe / known-busy / uncertain-then-quarantine. That taxonomy is a
   design deliverable. It is where the hard states live.

4. Two sources of truth is the failure mode to design against. Contracts
   (human-editable, versioned, identity by digest) versus projections
   (regenerated, never authoritative) must be a crisp mechanical boundary.
   Any manual edit to a generated `tickets/*.md` or `BOARD.md` must be
   ignored or flagged by a check, not trusted.

## Architectural fork the spec leaves ambiguous

V1 is daemonless: every `codic` call locks, mutates, unlocks, exits. V2's
"controller owns scheduling, leases, launch/rotation, parks workers without
polling" reads like a long-running daemon. That is a large operational
change and the spec is unclear.

Recommendation: keep M0-M2 daemonless. Each `codic` command is a controller
transaction that replays and reconciles on entry, then acts, under the
existing single-writer lock. Introduce a supervisor loop only in M1/M3 for
lease expiry and wake delivery, and only if polling is genuinely needed.
This preserves V1's operational simplicity, and flock already gives
single-writer. A daemon is a decision that can be deferred, not baked in on
day one.

## Conflicts and missing authority to surface

- Command surface. The spec's illustrative CLI (`start`, `pause`, `drain`,
  `resume`, `decide`, `law apply`, `reconcile`) does not match V1's real
  surface (`launch`, `stop`, `prompt`, `ticket new/move`, `verdict`,
  `report`, `window`, `check`, `board`). BOOT.md warns not to assume the
  proposed layout. Which commands survive, rename, or are new is
  maintainer-facing UX and needs a maintainer decision, not a silent rename.
- Spend and quota are greenfield. Section 8's monetary authorization and
  provider quota have no V1 basis; V1 tracks zero cost. Correctly out of
  scope for the M0-M2 mock-worker proof. The first slice must not pretend
  to enforce spend.
- Migration is lossy by nature. V1 has no event history, only current state,
  so a V2 genesis import is a reconstructed snapshot, not an equivalent
  journal. The spec already makes migration a separate explicit maintainer
  operation with backup and rollback, never automatic. The import must be
  clearly marked as a snapshot.
- Project-specific assumptions. The spec's non-goals require the generic
  scheduler to carry zero downstream-project, hardware, or provider
  assumptions. The repository stays fully generic on that.

## Reuse and gap map

| V1 module | V2 disposition |
|---|---|
| `state.py` `atomic_write`, `state_lock`, `sha256_file`, hash chain, `git` | Reuse directly as journal + single-writer primitives |
| `ticket.py` front-matter parser/renderer, `contract_sha`, typed counters | Reuse for readable projections and contract identity |
| `config.py` `Codic` paths + TOML defaults + role config | Reuse for layout and configuration |
| `harness.py` `Backend` ABC + Herdr/Tmux/None, `validate_name` | Reuse for M1 worker launch and prompt |
| `check.py` invariant enforcement (I1-I24) | Reuse the pattern for mechanical laws |
| `board.py` board generation | Reuse as a projection generator |
| Orchestrator role, epoch/watchdog, lifetime burn budget | Remove; replaced by controller + policies |
| Event journal, reducer, projections | New (M0) |
| Single-writer controller, idempotent ops, fencing epoch | New (M0) |
| Dependency DAG, eligibility, atomic claim, reject/requeue | New (M0) |
| Structured verdicts, reviewer independence, provider/quota model | New (M2/M4) |
| External-action reconciler, resource windows, service drain/restore | New (M1/M3) |
| Law schema validation (mechanical/judgment/authority) | New (M4) |

## Milestone-aligned sequence

Amendment (2026-12-03): fixed role seats are replaced by a dynamic generic
worker pool (fungible slots; global/role/model/provider concurrency limits
derived from the journal; ordered model eligibility; model-family independence
for review/approval; provider availability/quota/spend tracked separately from
concurrency; no auto-escalation to unauthorized paid models). The full
lifecycle is the canonical always-enabled state machine; no approval/merge
bypass modes. SPEC §6/§7/§10 updated to match.

- M0 State and CLI: DONE (`f75c8a0`). Versioned event journal + deterministic
  reducer, single-writer lock, atomic dependency-ready claims with fencing
  epoch, reject/requeue, crash recovery. Daemonless. No LLM. 17 checks green.
- M1 Worker lifecycle: DONE (`65b8ed8`). Runner loop, backends, intent journal,
  reconciler, leases, checkpoints, quarantine. 13 checks green.
- M2 Verification and integration: IN PROGRESS. Canonical lifecycle
  review_ready→approval_ready→merge_ready→merging→done; verdicts bound to
  commit+contract+evidence; mechanical reviewer/approver model-family
  independence; stale-verdict invalidation; serialized merge with
  intent-before-git and Git-verified completion; immutable content-addressed
  evidence; dynamic generic worker pool scheduling (global/role/model/provider
  limits, model selection, independence-aware dispatch, atomic resource
  reservation) with deterministic mock workers.
- M3 Resources: exclusive external windows, service drain/restore, detached
  supervisor recovery, concurrent unrelated work.
- M4 Maintainer laws and policy: validated law changes, standing authority,
  amendments, objective progress, exceptional decisions via CLI; provider quota
  observation and monetary accounting.
- M5 Bootstrap and adaptation: bounded planner/architect, validated
  dependency-linked proposals.
- M6 Usability and migration: optional TUI, docs, migration dry run/export,
  pilot on a disposable project.

## First vertical slice (M0)

Daemonless, database-free, reusing V1's `atomic_write` / flock / sha
primitives. Deliver a disposable-project demonstration where deterministic
mock workers claim dependency-ready tickets, submit work, receive
independent structured verdicts, requeue rejected work, and integrate
approved results, with no permanent LLM orchestrator. Prove competing
claims, stale lease submissions, duplicate events, and controller restart
recovery.

## Open decisions for the maintainer

1. Daemon versus per-invocation controller. Recommendation: per-invocation
   for M0-M2, supervisor loop deferred to M1/M3.
2. Command surface: which V1 commands survive, rename, or are new.
3. Confirmation that spend/quota enforcement and migration stay out of the
   M0-M2 proof scope.
