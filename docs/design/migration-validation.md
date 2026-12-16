# Design: migration, rollback, and validation strategy

Status: design deliverable, implemented on `phase5-policy-lifecycle` (the
validation program §6 is green; the cutover is rehearsed on a disposable
fixture, see `docs/validation/MIGRATION-RECORD.md`). No live-state change is
authorized; production cutover still requires the maintainer decision (§1, §8).
Depends on: ADR 0001 (I3, I9). Companions: `implementation-phases.md`.

## 1. Authorization gate for live migration

Live Ninox state is migrated only after ALL of the following pass and are
reviewed:

1. Replay-equivalence: old reducer vs new reducer on a copy of the live Ninox
   journal produce mapped-equivalent state (report reviewed).
2. Full behavioral acceptance suite green (§6), including the Ninox policy-pack
   equivalence tests and the crash-injection matrix.
3. Fresh two-project validation green (§6.4, §6.5).
4. Cutover rehearsal (§3) executed end-to-end on the live-state copy, timed,
   with rollback rehearsal included.
5. Maintainer approval of the validation report.

No destructive step against live state precedes item 5.

## 2. Pinned V2 baseline artifact

Rollback and equivalence work against a reproducible artifact, not a moving
branch:

- Build the V2 wheel + sdist from the `v2-final` commit; record sha256 of each
  in `MIGRATION-RECORD`.
- Record: exact `capacity.toml`/`policy.toml`/law files, Python version,
  journal sequence number at baseline, evidence store digest, and the host
  toolchain (git, Herdr versions).
- The pinned artifact is installed in an isolated venv kept available through
  the whole migration window.

## 3. Quiesced cutover procedure

1. **Quiesce**: stop Fleet admission (`codic pause`), drain or fence in-flight
   attempts to safe points; no worker may hold a live lease at cutover.
2. **Reconcile outstanding intents**: run V2 reconciliation; every external
   intent (launches, merges, device windows) is classified and resolved or
   explicitly quarantined before the snapshot. Unresolved external state is an
   error, not a warning.
3. **Fence the writer**: append a `cutover.fence` event (new schema version
   marker + fence token). The pinned V2 binary refuses further appends after
   the fence (version check), so a forgotten runner cannot write into the
   migrated journal.
4. **Consistent snapshot**: under the single-writer lock, tar `.codic` (events,
   evidence, contracts, laws, configs), checksum it, record the final journal
   seq. Snapshot includes the fence event.
5. **Migrate on the copy first**: run the migration against the snapshot copy;
   produce the replay-equivalence report; only then apply to live state as an
   idempotent, journaled operation referencing the snapshot checksum.
6. **Verify**: replay new-version journal, run doctor, compare derived state
   against the equivalence report.
7. **Resume**: start V3 Fleet; leases re-mint under V3 fencing; external
   resources re-verified before use.

## 4. Rollback strategy (two regimes)

A snapshot restore is only sufficient before production work resumes.

**Pre-production rollback** (cutover done, no real work yet on V3):
restore snapshot, unfence (documented maintainer act), run V2 binary. Clean.

**Post-production rollback** (V3 has accepted new transactions and/or external
side effects occurred): restoring the snapshot would destroy post-cutover
events, so:

1. Stop V3 Fleet; quiesce and fence again.
2. Archive the V3-era event stream (`events-v3-<seq>.tar`, checksummed) and
   the V3 doctor report. Nothing is discarded.
3. Restore the V2 snapshot into a V2 working root; unfence; resume V2.
4. Post-cutover work recovery: commits already merged stay (git history is
   never rolled back; V2 treats git as ground truth and can re-import
   integration facts as maintainer-recorded facts). Unmerged work is recovered
   from archived V3 checkpoints/notes and re-entered as V2 tickets.
5. Re-migration to V3 later replays the archived V3 stream through the
   migration tool (idempotent op ids prevent double-apply).

The archive-and-replay-forward path is rehearsed on the copy during §3.

## 5. External side effects

- Merged commits: permanent, reconciled as ground truth (never undone).
- Worktrees/clones: enumerated at cutover; live ones quarantined, stale ones
  removed after cutover by Fleet.
- Herdr panes/sessions: terminated at quiesce; V3 never attaches to pre-cutover
  sessions (epoch fencing).
- Device windows: a cutover during a device window is forbidden; the window
  must complete or be restored-and-quarantined first.

## 6. Validation program (expanded acceptance)

All run before live migration is authorized (item 1 of §1) and re-run at each
release boundary.

6.1 **Historical replay**: live Ninox journal copy replays under old and new
reducers; mapped states diff clean.

6.2 **Fresh execution**: end-to-end runs on a disposable repo seeded fresh (not
replay): full lifecycle under the Ninox policy pack, including rejection and
repair cycles.

6.3 **Concurrency**: parallel claim storms, competing submissions, duplicate
op ids, simultaneous verdicts; single-owner and single-accepted-result
invariants hold.

6.4 **Crash injection**: kill at every boundary: pre/post journal commit,
pre/post external launch, mid-merge-record, mid-note, agent+Fleet simultaneous
death without final notes (I10 demonstration, §core-fleet-interface 6).

6.5 **Unrelated-project validation**: a small repo with zero Ninox vocabulary.
(a) Core-only: tickets, knowledge, context, coordination used manually and by
an ad-hoc agent, no Fleet import. (b) Core+Fleet with default policy: unattended
autonomous operation on a supported harness (Herdr) with generic policy only.
Any need for Ninox-specific code in Core or Fleet is a defect.

6.6 **Policy-authority tests**: agent cannot apply/revoke policy, cannot
self-grant, cannot record verdicts on tickets it leases, overrides require
maintainer and are audited, revocation effects visible in doctor.

6.7 **Revision-binding tests**: amendment invalidates bound verdicts, new
commit invalidates commit-bound facts, evidence-pair rebind behaves per
policy, stale integration target refused, refusals explain counted vs stale
facts.

6.8 **Context reconstruction tests**: determinism (byte-identical replay),
budget bounds vs journal growth, mandatory-overflow incomplete result, Fleet
refuses incomplete-mandatory launches, supersession/refutation exclusion,
negative-result condition matching.

6.9 **Ninox effectiveness audit**: enumerate every current Ninox engineering
and operational requirement (gates, scope checks, qualification, independence,
budgets, device windows, repair bounds); each maps to a policy-pack declaration
or Fleet behavior with a passing test. The audit table is reviewed by the
maintainer; an unmapped requirement blocks migration.

6.10 **Unattended sustained operation**: multi-day disposable-project run with
session rotation, planner triggers, and recovery, requiring no manual step
that today's fleet does not also require (I7).

## 7. Genesis compaction deferral

`codic compact --genesis` is deferred until V3 architecture is validated and
stable (post Phase 6). History preservation is the default; compaction is an
optimization, and offering it early risks irreversible choices before the
schema settles.

## 8. Cutover authorization status (ADR 0001 Amendment A.4)

No production cutover is authorized. A provisional 30-60 minute maintenance
window is reserved for planning purposes only; the actual required duration
must come from the offline rehearsal (§3 step on the copy). Production
migration requires a separate maintainer decision after all validation,
migration, recovery, and rollback requirements pass. Ninox remains operational
on the pinned V2 deployment throughout development.

## 9. Open questions for review

1. Where the pinned V2 artifact and snapshots live (proposed: a dedicated
   backups volume, off-repo, checksummed).
2. Whether the V2-era query socket must stay up during the migration window
   for external watchdogs (would make it part of the cutover checklist).
