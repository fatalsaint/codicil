# Codicil operator reference

Start with [Operating Codicil](../docs/operations.md) for the commands you'll
use day to day. This reference goes deeper into ticket transitions, resource
recovery, and the reasons behind specific behaviors. The event journal under
`.codic/state/events` is authoritative. Codicil rebuilds `BOARD.md` and
`state/tickets` from it.

Sequence numbers in the journal are allocated above `state/events/.highwater`,
a durable marker of the highest number ever handed out — not merely above the
files that survive. Anything outside Codicil (a snapshot tool, a stray git
operation on the state directory) that deletes event files therefore leaves a
gap that `codic doctor` reports as `journal unrecoverable` and every replay
refuses, instead of re-issuing a deleted number to a different event (#163).
Never run git or cleanup tools inside `.codic/state`.

## Layout

```
<repo>/.codic/
  capacity.toml      worker pool, models, providers, resources, harness
  policy.toml        standing authority + monetary budget
  objectives.toml    objectives and the tickets that advance them
  laws/*.md          versioned laws (mechanical | judgment | authority)
  contracts/         immutable, content-addressed ticket contracts
  state/events/      the authoritative journal (append-only)
  state/evidence/    content-addressed evidence
  state/intents/     external-action intent recorded before the action
  state/BOARD.md     regenerated board (never edited)
```

`codic --codic <path>` selects the `.codic` root (default `./.codic`).

## Ticket lifecycle

`proposed → implementing → review_ready → approval_ready → merge_ready →
merging → done`, plus the recovery stage `integration_conflict` (see
Integration below). A rejection or failed implementation returns the ticket
to `proposed` with a new lease epoch; an integration conflict or failed gate
preserves the accepted work instead. Free-form status edits are refused; use
the validated transitions. Every mutation takes an `--op-id`; reusing an
op-id retries the same intent without double-applying.

With `[roles.architect]` configured, the runner also runs an opportunistic
qualification stage (issue #179): whenever a tick would otherwise idle a
slot, a short-lived architect session investigates the checkout read-only -
proportionally to the ticket's complexity - and records an explicit
QUALIFICATION for one proposed ticket (`codic ticket qualify`). The report
covers the files/functions/interfaces that matter, mechanisms to reuse, the
implementation direction, the COMPLETE initial write scope, conflicting
reservations, dependencies, integration gates, acceptance feasibility,
required resources/environments, and the invariants and risks. The outcome
is one of `qualified`, `self_sufficient`, `blocked_dependency`,
`blocked_reservation`, `research_required`, `contract_correction`,
`maintainer_decision`; a blocked outcome must name what would unblock it.
**2026-12-13 (#244):** `blocked_dependency` now names its blocker
STRUCTURALLY - `codic ticket qualify T --outcome blocked_dependency
--blocked-by TICKET` (repeatable; the blockers ride the qualification and
never overwrite declared dependencies - each re-qualification replaces its
own blockers cleanly). The re-qualification check treats a dependency
block as mechanically cleared only when a declared dep or named blocker
exists and ALL of them are done: a blocked_dependency that never named a
dep PARKS (it waits for an amendment, a new digest, or a maintainer
action) instead of re-dispatching a full architect session every few
minutes forever - the live fleet burned one sol architect run per ~5
minutes on T53 this way. Misplaced use is refused: other outcomes,
self-blocks, and cycles. The architect prompt states the rule.
The architect may fix what it finds through the existing `codic propose` /
`codic ticket amend` paths, under the same standing-authority rules as
everyone else.

**Admission gate.** While an architect is configured and the project has not
set `[qualification] required = false` in `capacity.toml`, a ticket is not
implementation-claimable without a valid qualification for its CURRENT
contract digest: `claim` refuses, `claim --next` skips it, `codic run`
prints the block in its `blocked` report, and `codic doctor` lists every
ticket waiting under `unqualified`. Only `qualified` and `self_sufficient`
admit. A maintainer can override a block for one contract revision
(`codic ticket qual-override <id> --by NAME --reason ...`); the override is
bound to the digest and dies with the next amendment, like everything else.
Qualification is also bound to the source revision investigated: commits
that touch nothing in the ticket's scope do not invalidate it, but a commit
through the scope does, and the ticket re-queues for revalidation. Blocked
outcome re-queue automatically when their condition verifiably clears (the
conflicting reservation is gone; the blocking dependency is done). Blocked
outcomes never consume an attempt and never count toward the #158 loop
budget - the ticket is held before any claim happens. `contract_correction`
and `maintainer_decision` additionally OPEN a maintainer decision
(`qualification:<ticket>`, visible in `codic decisions`) instead of waiting
silently. And the gate cannot starve a ticket when the architect itself is
broken: after three consecutive qualification-stage failures on the same
contract (launch or protocol), the runner records a `ticket.qual_bypass` -
a bounded, digest-bound, journalled escape - admission proceeds
unqualified, and `codic doctor` lists the ticket under `qual_bypassed`
until the route is fixed or the contract amended (issue #181). Without
an architect configured - or with `required = false` - the stage degrades
to the old advisory behavior: a plan for anything unscoped, never a gate.
The plan reaches the implementer as guidance; the contract still wins.

**2026-12-12 (#240, issue #239): mechanical gate kinds are exempt from the
admission gate.** A contract with `kind = "acceptance"` or `"validation"`
exists to be judged mechanically - and `ticket_qualify` refuses to qualify
one ("mechanical, not qualified"), `ticket_scope` refuses to scope one,
and the #181 auto-bypass already skips both kinds. Claim and the dispatch
qualification block did not, so a gate ticket dead-ended `proposed`
forever: the admission demanded exactly the qualification no operation
could produce, and each gate needed a manual `qual-override` - or the
project had to disable qualification wholesale. The exemption now lives
in one predicate, `planning.skips_qualification`, used by the claim
admission, the dispatch qualification block, the #181 auto-bypass sweep,
the scope dispatch, the `claim --next` queue and `codic doctor`'s
`unqualified` list: the gate ticket claims, stays on the queue, runs its
evidence-and-judge lifecycle with qualification enforced, and shows no
phantom qualification block. Ordinary implementation tickets are
unaffected: the admission gate still refuses them without a qualification
or override.
The `gate-m0-1` hunks under `Local ops patch 2026-12-12` markers in
`lib/codic/runner.py` and `lib/codic/controller.py` are droppable after
this ships.

A qualification session
starts in a fresh isolated clone of the repository (`.codic/state/reviews/`,
removed when the session retires) — the operator checkout is an agent project
pinned to whatever it first used, and a shared directory makes an interactive
TUI inherit that stale session — and its clone config pins the launcher's
declared `default_agent` alongside the role model, so an operator-level
global default can never hijack the launch (#169). A launch failure is
journalled as `scope.launch_failed` (visible in `codic status`) and printed -
a dead architect must never look like an idle tick - and three consecutive
failures on the same contract pause qualification for that ticket until an
amendment or `codic attempts clear` re-arms it. A live architect is never cut
off mid-read either: reconciliation classifies a scope session as busy while
its ticket's lease epoch is unchanged (the session does not lease the ticket -
the ticket stays proposed), and only a superseded epoch fences it (#189).

The pin itself fails closed (#192) and covers every interactive launch,
including the boot planner's temporary pane (#194). A model with no
`agent_model` bound is a misconfiguration, not a license to launch unpinned:
writing the clone config raises, and every launch path refuses the dispatch
(journal-visible, with the reason in the blocked report) rather than starting
a session that would resolve the operator's global config - the
metered-fallback path. The same
issue closed the orphan-pane hole: a pane that outlives its scope clone loses
its project directory and silently inherits that global config, so before a
re-dispatch deletes a scope clone, reconciliation stops the sessions on it
and closes any pane whose cwd is inside it - panes are found by cwd prefix,
because an orphan pane carries no reliable agent name.

A qualification releases its architect role slot the moment it lands:
`worker.end` is recorded when the qualification is journalled and the
session retires, and reconciliation sweeps any scope reservation whose
session is no longer live - a crash or a fenced failure leaks nothing, and
a restart cannot resurrect a leak because the sweep reads the durable
ledger (#195). Scope op ids are unique per launch because the session
name is deterministic (`arch-<ticket>`): a stable id would dedup the
re-dispatch's `worker_start` and run the architect uncounted against
`roles.architect.limit`, or dedup the second `worker_end` right back into
a leak. `codic doctor` reports `leaked_workers` - reservations the sweep
would release while the session is gone - so a stopped runner's leak is
visible instead of a silent deadlock at limit 1.

Every dispatch op id carries a per-launch nonce, start and end alike
(#198): session names are reused, and a name-derived op id lets journal
dedup replay a released dispatch's cached `worker.start` - the runner
takes the replay for a granted slot and launches a pane with no ledger
entry, uncounted against role, model, provider and global limits. A
session is also only declared dead after two consecutive failed
observations (the sweep and the finalize fence keep separate counters),
so one transient harness error neither releases a working session's slot
nor fences its live work. `codic doctor` checks the mirror invariant as
`uncounted_sessions`: a live session with a launch intent and no
reservation.

Source-moved revalidation (#179) keeps its pane (#199): a ticket
qualified at the current contract digest whose qualification revision
is older than HEAD is revalidating, so the scope session is NOT landed
even though the digest matches - it survives until the new revision is
journalled, instead of being retired and re-dispatched every tick.

A failed integrator launch is bounded and visible (#203): the failure
prints (`recover launch failed ...`), lands in the blocked report, and
counts against the recover guard - at the cap the stage stops
re-claiming until an evidence change or `codic attempts clear` re-arms
it, so `resolve_epoch` cannot storm while nothing launches. The herdr
agent-start readiness wait is `[harness] start_timeout_secs` (default
60): a cold model cache or large recovery worktree that needs longer
gets it configured instead of failing silently.

An integration resolution ends the integrator's slot (#206):
`resolution_submit` releases the held resources, and the runner records
`worker.end` when the ticket leaves `integration_conflict` - a conflict
no longer burns a provider seat permanently. A dead `int-<tid>` pane is
swept like any other session kind, which also frees the stale
reservation that used to block the recover stage's re-dispatch, and
`codic doctor` lists recover zombies under `leaked_workers`.

A stale resolver slot cannot storm the re-claim (#215): the recover
path owns its `int-<tid>` session name, so before re-dispatching it
releases any reservation that name still holds (a refused launch, a
failed auto-resolution, or a crash between `worker.start` and
`recover_claim` leaves a slot with no pane and no intent to free it).
The slot is also reserved BEFORE the re-claim, so a refused launch
never consumes a `resolve_epoch` - the claim only lands once the launch
can proceed, and every failure between claim and recorded intent ends
the slot and counts against the recover guard. The clean auto-merge path
(no pane, no intent) ends the slot itself. T15's 161-epoch storm cannot
recur: epochs advance only with launches.

Idle collection is atomic with a journalled outcome (#208): when an
implementer pane goes idle, the runner finalizes the attempt and retires
the session only once a `ticket.submit` or `attempt.fail` stands in the
journal. A refused submit (the CLI's fence text, e.g. `resubmits
already-rejected revision`) becomes `attempt.fail` with an
`infra:`-prefixed reason carrying that text, plus `worker.end`, so the
ticket returns to `proposed` with the reason visible instead of
stranding on a dead lease. A journal-busy error keeps the launch intent
and retries next tick; a quarantined or held ticket refuses the outcome
record, and there the intent is kept as the only pointer to the
worktree. Operator note: a rejected revision is deduped by the verdict
guard, so an evidence-only fix (amending nothing, re-submitting the same
commit) can never land - the fix needs a NEW commit sha on top of the
rejection before the resubmit is accepted. **2026-12-13 (#247):** that
dedup is now bound to the verdict's contract, not the sha for eternity. A
contract amendment that changes the contract or deps invalidates verdicts
recorded under the old digest, and it now drops their rejected-revision
pointers too - the review reruns against the new contract and re-binds.
A PA ruling delivered through the contract channel that sanctions
previously-rejected content therefore unblocks the SAME revision under
the new digest instead of deadlocking every future attempt (fleet T17,
revision 9308a701: ruling-invalidated rejection + complete tree =
infinite infra-attempt cycle). Priority-only and profile-only amendments
change no digest and keep the pointer.

**2026-12-13 (#252):** the door also opens for the evidence-only repair,
without any amendment. A rejecting verdict now records the evidence
bundle it bound to. If the newest rejection of a rejected sha references
that bundle - its findings quote the digest (full or as a prefix) or
name it in evidence terms - the SAME sha may be resubmitted iff the
submission carries a NEW evidence digest: the verdict re-binds to
(commit, new evidence) and the review reruns on the fresh bundle. The
fleet case (ninox T17): an approver rejected f2b71748 because the
acceptance manifest relabeled an older bundle; re-running the acceptance
chain left the tracked tree clean, so collection finalized the same sha
with fresh evidence - the only corrective action the finding asked for,
previously un-ingestable, burning attempts and corrective turns. A
code-based rejection still needs a new commit sha (or the #247 contract
amendment). Reviewer/approver note: an evidence-grounded finding must
cite the rejected bundle's digest or name it in evidence terms, or the
escape stays closed. Rejections journaled BEFORE the tagging carry no
bundle pointer; #255 gives those a stricter text arm - the findings must
cite a hex digest (12+ chars) or a strong evidence phrase (evidence
bundle / manifest / relabel / raw hashes / run log), and the submitted
digest must differ from the ticket's recorded evidence.

**2026-12-13 (#256): evidence plumbing two-part fix.** (1) Session
residue - the run log, its `.codic-evidence*.md` drafts, and the
generated agent config - is exempt from write-scope verification
(#175): the fleet lost a full attempt when collect refused a runner
draft artifact as a scope violation. Collection still removes the
residue from the tree before committing; drafts are folded into the
evidence. (2) `codic evidence attach <tid> --cmd "<command>"`, run from
the implementer's checkout, executes a gate during the attempt and
records command, exit code, output, and the tree bytes it ran against
(as a Git tree sha). The next finalize inlines the records into the
submission evidence marked BOUND or NOT-BOUND against the tree of the
commit actually submitted - host-suite results now reach the reviewer
bound to the revision they verified, and a suite that ran before later
edits moved the tree is visibly not-bound rather than silently
presented as current.

**2026-12-13 (#259): declared scope is not a held reservation.** Five
proposed tickets declaring one shared manifest each counted the other
four declared contracts as reservations, so the `blocked_reservation`
recheck could never clear and the first claim was unreachable (fleet
M1, T18/T19/T21/T23/T28). Reservation semantics are now status-bound:
only ACTIVE tickets hold a write scope - implementing plus the
review/approval/merge states - and unclaimed proposed contracts hold
nothing until claim. The recheck, dynamic scope requests, and
`codic scope show --check` all evaluate ACTIVE holds; a path merely
declared by unclaimed peers reports as a claim race the first claim
wins. Claim itself arbitrates atomically: a claim overlapping an active
hold is refused with the holder named, and the dispatch stage shows the
same block instead of spending a claim each tick. Ownership still
survives correction turns and review rounds (the ticket stays in the
active states), and blocked work is reconsidered automatically when the
holder completes. Operators: nothing to do - tickets parked with
`blocked_reservation` on declared-only overlaps requalify on the next
tick after deploy.

Device work runs on the lane (#210): a ticket that needs the device
declares it on the contract - `--resource gpu0` or `--requires-device`
(the flag resolves to `[harness] device_resource` at claim) - and the
exclusive resource then serializes attempts, drains stay
non-preemptive, and the resource's hooks wrap the pane: pre-exec runs
before the implementer pane starts (dispatch defers the launch until
the lane reports ready), restore/health run when the attempt releases
it, and `codic resources` shows the device held for the whole attempt.
Declaring the obligation takes effect immediately: an amendment that
changes resources or the device flag requeues the lane-less lease, the
next claim reserves the lane, and the acceptance window reads the
contract too, not just the claim-time copy. The operator stopgap -
draining gpu0 while device panes are alive - is no longer needed; with
the lane holding, a drain would only block the device tickets' claims.

Fences stop dispatch and abort unstarted windows (#225, 2026-12-11): a
quarantined or held ticket never gets a deferred pane launched behind the
fence, and a fence landing while its device window is open but the workload
has not started releases the lane into draining immediately - restore/health
run and the lane frees only on a verified restoration, which is the path
that lowers the device-side `window.open` marker. Ops no longer needs a
manual `gpu-restore.sh` after fencing a ticket mid-window. A qualification
pane that lingers past its own submit and the claim it fed is a benign
handoff: scope sessions never hold leases (#189), so the reconciler
terminates the stale pane quietly and the fresh claim is NOT quarantined
(the false-positive `stale worker session ...; lease superseded` fence is
gone). A genuine second live lease-holder still fences.

A resumed ticket's lease re-attaches by itself (#227, 2026-12-11):
quarantine fences the lease (nulls it) and resume lifted only the fence,
so the resumed attempt's still-live pane had every heartbeat, submit and
fail refused as `leased to None` forever - the liveness sweep cannot
expire a lease that is already `None` under a live session (T16 ~5h,
T49 ~2.5h), committed work orphaned silently, and the device lane sat
`ready in_use=1` behind the zombie until ops requeued by hand. Now a
refused heartbeat renewal re-attaches the current attempt through the new
`ticket.lease_reclaim` (pinned to the same lease epoch and the ticket's
own pane session) and renews in the same tick; if the pane died first,
the protocol-fail path re-attaches the same way so the attempt fail
lands, the ticket re-dispatches, and any unsubmitted commit is journalled
(via the one #159 corrective turn when that was dispatched). The recovery
deadline was never the culprit - deadline expiry only pins the lane by
design - but the re-attach re-arms the lease deadline, so an abandoned
resumed attempt still expires and sweeps normally. With the lease revived
the submit path releases the lane as usual (verified restore, marker
down); no manual `gpu-restore.sh` after resume.

Single window ownership (#210 addendum): a payload that runs its own
drain/workload/restore window owns the device for its duration; the
harness hooks refuse while that window is live (host-side lock, hook
exit 6). Exit 6 is a busy signal, not a failure: the reconciler backs
off and retries - an acquisition returns to free so the acquire pass
re-runs once the lock drops, a restore keeps draining and relaunches
under the drain's original recovery deadline. A live payload window is
never quarantined; a payload that holds the device past the deadline
quarantines the lane ("payload window held past the deadline"), and a
dead payload releases the lock with its process, so recovery still
completes.

Device admission inputs and the identity split (#248): the runner now
signs every device handoff. Pre-exec hooks and window workloads receive
`CODIC_HANDOFF`/`CODIC_HANDOFF_SIG` (plus plain `CODIC_TICKET`,
`CODIC_EPOCH`, `CODIC_RESOURCE`, `CODIC_ISSUER`, `CODIC_QUARANTINE`)
built from journal state at issue time; the HMAC key lives at
`state/handoff.key` (0600, created on first use, stable across restarts).
A hook gate calls `codic handoff verify "$CODIC_HANDOFF" --sig
"$CODIC_HANDOFF_SIG"` - every refusal names its reason (`signature`,
`stale-epoch`, `future-epoch`, `quarantine-drift`, `fenced-since-issue`,
`drain-drift`), and verification re-reads the journal, so a correctly
signed stale snapshot is still refused. Fleet hooks must stop defaulting
`${CODIC_EPOCH:-0}` and watchdogs must stop trusting hook-updated
mirrors: `codic query admission gpu0 --admit` answers from the journal
(0 admit, 1 deny, 2 admission-unknown - exit 2 means "cannot read",
never "safe"; a recovery path on 2 holds the fence). Same-UID workers
share nothing: mode bits do not isolate them from journal or key. The
supported deploy shape (`deploy/` in this repo): the controller identity
owns `.codic` state at 0600, `codic serve --socket PATH
--group-readable` exposes the read-only query surface (ticket, resources,
admission, handoff, ping - SO_PEERCRED uid echoed in every reply), and
worker sessions join only the socket group. The socket cannot mutate:
the allowlist dispatch never takes the writer lock, and the journal is
byte-identical while serving (pinned by the bounded tests).

The build cache is garbage collected (#211): the fleet's build wrapper
keys one cargo target dir per worktree path under
`[harness] cache_root`/target, and nothing used to remove them - the
cache filled the disk and killed the runner mid-journal. The runner
sweeps periodically (`cache_gc_interval_secs`, default 300): live
worktree dirs under `state/` are encoded with the wrapper's key rule and
their cache dirs kept; every other target dir older than
`cache_grace_secs` (default 3600, which protects builds started outside
Codicil) is deleted - a merged ticket's clone is journalled and removed
by the merge backend, orphaning its cache dir on the same sweep.
`cache_max_bytes` adds an LRU backstop (oldest first; a trimmed live dir
is a rebuild, never a correctness loss). Only dirs under `target/` are
touched; the shared registry/caches beside it are never pruned. An empty
or absent `cache_root` disables the sweep.

```
codic ticket add 1 --title T --role implementer --question Q --accept A \
     --file src/a.py --blocked-by 0 --objective ship
codic ticket show 1 | codic board | codic status
codic claim --next --worker w1            # or: codic claim 1 --worker w1
codic submit 1 --worker w1 --epoch 1 --commit SHA --evidence EV
codic submit 1 --worker w1 --epoch 1 --commit SHA --evidence-file EV.md  # run-log sized evidence (#229)
codic verdict 1 accept --reviewer r1 --commit SHA --model mr      # long findings: --finding-file F.md
codic approve 1 accept --approver a1 --commit SHA --model ma
codic resolve show|claim 1 --integrator i1      # integration recovery
codic resolve submit 1 --integrator i1 --commit SHA --evidence EV  # or --evidence-file
codic resolve escalate 1 --integrator i1 --reason "contract defect"
codic requeue|hold|resume|cancel 1 --reason ...
codic ticket priority 1 high              # class name or integer
codic ticket prioritize 1 urgent          # equivalent
codic ticket scope 1 --by arch-1 --guidance-file plan.md --contract 3f2a81c04d55
                                          # recorded by an architect run; the
                                          # runner dispatches those itself
codic ticket profile 1 deep               # execution profile (capability tier)
codic ticket amend 1 --priority high      # prospective; active work is not preempted
codic ticket amend 1 --profile deep       # prospective; supersedes escalation
codic ticket amend 1 --accept "new scope" # invalidates bound verdicts
codic ticket qualify 1 --by arch-1 --outcome qualified \
     --guidance-file plan.md --source-revision SHA --contract 3f2a81c04d55
                                          # the admission gate (#179); blocked
                                          # outcomes require --reason
codic ticket qual-override 1 --by ops --reason "accepted risk"
                                          # maintainer-only, digest-bound
```
`--file` ADDS to the declared scope (issue #175): an amendment naming new
paths never silently drops the prior list - a rev that lost a file fenced
the very edit the next rejection required. Replacing the list is explicit:
`--replace-files`.

Run the fleet: `codic run --max-workers 3 --interval 1.0`. The runner is a
foreground loop, not a daemon; stop it any time. Restart reconciles from the
journal and never double-launches or leaks capacity. Reconciliation releases
assessment slots (review/approve/acceptance) and implementation slots whose
ownership has ended (dead session, no intent matching the live lease epoch;
issue #173), and expires `implementing` tickets even when a crashed path
cleared their lease deadline, so no ticket can sit unclaimable forever.
A dispatch refusal is never silent: each tick that rejects work prints one
`blocked [<phase>]: ticket <id>: <reason>` line per refused ticket (#221 -
a phase can carry several, and an earlier rejection is no longer masked by
a later one), and `dispatch unblocked` when the phase moves again; the same
map rides the tick report as `blocked`, describing the current tick only.
One refusal is checked before the claim
even happens: a repair ticket citing a producer commit (the rejected commit
whose findings it must fix) is qualified against that commit's actual diff
(`git show --name-only`) - while the producer touches paths outside the
contract's effective scope, dispatch holds and names them, because every
attempt would otherwise burn a write-scope violation while performing the
correct repair. `codic ticket amend <id> --file <path>` closes the gap
(issue #175).

A stale producer pointer is droppable (#232, 2026-12-12): the #175 gate
above assumed the cited producer commit is real work still worth
declaring - but a PROPOSED ticket can also carry the pointer of a lost
attempt whose commit touches a path the amended contract no longer
declares (live: T23, `debb2e2` and `opencode.json`). Then the gate blocks
every claim forever while requeue refuses ("proposed; nothing to
requeue"), attempt-fail needs a lease, and `--file` can only ADD paths -
the only lever was declaring the trap file, baking harness config into
the ticket's write scope. `codic ticket amend <id> --clear-producer`
journals the honest escape: it clears the stale commit and drops the
`rejected_commit` pointer (textual findings survive - the repair guidance
stays readable), works only on proposed tickets that actually carry
producer lineage, and cannot be combined with contract edits. The
divergence blocked note now names the op instead of repeating "diverges"
with nothing to call.

Pause holds at the dispatch point (#217): `worker_start` re-reads
admission inside its transaction, so a `codic pause` committed before the
call blocks it the same tick - the fleet race was pause -> verdict ->
approver start in three consecutive events. Every dispatch phase
(review, approve, recover, qualification, planning, and the merge
integration run) re-reads admission at its head too, so pause means what
it says: no new reservations, current holders finish. Stage-chained
launches (review->approve, approve->merge, conflict->integrator) are
suppressed while paused; finalize, settle, dead-slot sweeps and resource
recovery are never gated, and `worker_end` always lands. Killing a
worker while paused no longer loops through crashed re-dispatch: the
re-launch waits for `codic start`. The blocked report carries
`admission: admission paused: no new launches, in-flight sessions
finish` while suspended.

### Write reservations

The ticket contract's file list is a planning estimate, not an ownership
ceiling. Engineering boundaries (question, acceptance, protected paths) are
immutable without amendment; *write ownership* is a lease-bound reservation
the active assignment can grow deterministically.

```
codic scope request 1 --worker w1 --epoch 1 --add src/kernels/mod.rs \
     --op scope-1-1                  # granted: journal event, session keeps running
codic scope show 1                   # initial, granted, effective scope
codic scope show 1 --check src/b.rs  # free | blocked_by ticket | protected
codic scope request 1 --worker w1 --epoch 1 --drop src/b.rs --op scope-1-2
```

A grant requires a valid, unfenced lease; adds are rejected if protected
(`[scope].protected` in `policy.toml` — amendment territory), already covered
by the ticket's own scope, or overlapping the effective scope (declared files
**plus** granted reservations) of any open ticket — pending-integration work
keeps ownership until merged or cancelled. The rejection names the blocking
ticket and, when the holder itself cannot progress, says so (`held:` /
`quarantined:` - release, resolve or cancel it to free its scope); a
QUARANTINED ticket's scope is dormant and blocks nothing, because a fenced
ticket cannot move and must not freeze live work either (issue #175).
Conflicts never preempt, never force a restart, and never consume a
repair attempt — an unresolved conflict is an operational dependency. A grant
touches neither the contract, its digest, nor the lease, so completed review
and approval stay valid. Drops release dynamically granted paths (freeing them
for other tickets); contract files are amended, never dropped. Submission and
merge verify the complete ticket delta against the effective scope, and
reservations reconstruct exactly from the journal after a restart.

## Worker completion and agent lifecycle

With the Herdr backend, agents never write marker files and chat output is
never authority. Each stage completes by exactly one journal transition:
implementer `submit` (built by the controller from the agent's clone),
reviewer `verdict`, approver `approve`, integrator `accept`. Every agent
prompt embeds the controller-issued submission command with identity fixed
(ticket, reviewer/approver/worker name, commit, lease epoch, idempotent
op-id); the agent fills only the decision word and the reason/finding text.
A submission carrying a stale epoch or the wrong commit is refused.

Each tick the runner reads Herdr's own lifecycle for every owned session —
`working`, `idle`, `blocked` (awaiting approval input), `done`, `gone` — and
reconciles it against the submission state. A prompt is only sent once the
pane reports `interactive_ready`: a prompt typed while the TUI is still
loading is lost, which is what made agents settle idle seconds after launch
with no task (#169):

- `working` resets the idle window; long tool runs are never interrupted.
- `blocked`/`unknown` are never auto-answered and never nudged.
- `idle`/`done` without the stage's transition start a grace window
  (`[harness].idle_grace_secs`, default 120). One bounded correction request
  is sent to the same session containing the exact command. If submission
  still has not landed within `correction_grace_secs`, the attempt is fenced.
- `gone` (unexpected process exit) is fenced on the next tick, not at the
  lease deadline. The lease deadline remains the last-resort fallback.
- An attempt that ends with **nothing at all** - a settled or exited
  worker whose tree holds no changes and no commit ahead of the checkout -
  gets one corrective protocol turn on the same lease before it is burned
  (#159): a fresh session in the same tree, prompted to end only with
  finished work or an explicit `attempt-fail`. One turn per attempt
  (ticket, lease epoch); a second silence fails the attempt with a reason
  that distinguishes it from a crash.

**2026-12-12 (#242): verification-only contracts (`ticket add --evidence-only`).**
Some tickets exist to *record verification*: the base tree already satisfies
the functional acceptance and the work product is the run-log evidence. The
no-work guard gave such contracts no satisfiable submission path - the live
fleet burned 3 attempts of `agent produced no changes` on one (T51) until
ops amended the contract purely to force a nonzero diff. With the flag, a
submission at the current tip with zero tree changes is accepted when the
run log (`.codic-evidence.md`) is non-empty; an empty run log still fails
with a reason that names the missing evidence. The corrective #159 turn is
skipped for that shape, the implementer prompt says the tree may stay
clean, and re-verification of the same revision with a new run log is not
refused as a resubmission (for this kind the evidence IS the work). The
integration machinery is unchanged and already supports it: an ancestor
candidate runs the gates against the current target before the integration
counts as verified (#142) - zero work is recognized by ancestry, so the
guarantee holds even when another ticket merges mid-attempt. The flag is a
maintainer-authority contract obligation: flipping it in either direction
(amend `--evidence-only` / `--no-evidence-only`) is an execution-obligation
change - it fences active work, invalidates the verdict and requeues, like
the #210 device obligation - so an accepted zero-diff verdict can never
silently survive under a retracted flag. After a rejection the ticket
requeues and re-verifies the same revision with a better run log: for this
kind the evidence is the work, so that resubmission is not refused, and the
#175 producer-divergence gate (whose pointer would be whatever commit
happened to be main's tip) exempts the contract. The `done` transition
keeps the durable merge verification consistent: a completion naming
anything other than the verified merge is refused as stale.

Fencing is a **protocol failure, not an engineering verdict**: the implementer
stage requeues via a non-substantive `attempt.fail` (no profile escalation);
review and approval simply release their slot for re-dispatch; a gate requeues
the same way. A missing submission never records a reject verdict. Three
protocol failures at the same evidence stop re-dispatching that stage (guards
in `.codic/state/lifecycle/guards.json`); any scope/evidence change opens a
fresh window. A maintainer may delete a guard entry to re-arm the stage once
the underlying launch problem is fixed; a reconciled failure retires its
intent, so clearing the entry no longer re-inflates. Panes and sessions not
owned by the controller are never read, prompted, or closed.

**Lost pointers recover, never idle silently.** The fence's journal
transition lands *before* the launch intent is retired; a transition refused
(fenced ticket, superseded lease) keeps the intent so the worktree never loses
its pointer. Each tick the sweep also checks every `implementing` ticket whose
session has no intent at all (crash recovery mid-launch): a session confirmed
`gone` is finalized from its worktree — committed work plus the run log submit
as they are, and an attempt that produced nothing is fenced as a substantive
work-product failure — while a session that cannot be proven dead (`idle`,
`blocked`, `unknown`) is never seized. Either way a `worker_orphaned` blocker
appears in `codic blockers`, `codic decisions` and `codic status`
(`"orphaned": true`) until the ticket leaves the attempt or the pointer
returns.

**Run-log sized payloads ride files, never argv (#229, 2026-12-12):** a
single argv string caps at 128 KiB on Linux (MAX_ARG_STRLEN) and the exec
dies with E2BIG before python starts. A long-context session's run log
embedded in the finalize `submit --evidence <text>` killed T26-e11
minutes after its acceptance gates passed; the clean commit waited on
ops. Finalize now writes the evidence to a temp file and submits with
`codic submit --evidence-file`; `resolve submit` takes the same form and
`verdict`/`approve` take `--finding-file` for agent-sized findings.
Agent prompts that embed a large diff or SPEC (reviewer, approver,
planner) are handed over as a file the agent reads instead of one giant
argv string. Nothing is truncated: bound evidence and findings reach the
journal byte-for-byte.

**A submission is only recorded once the repo can resolve it.** Finalization
fetches the clone's actual `HEAD` — never a branch name reconstructed from
ticket and epoch, which can differ from what the clone has checked out — and
verifies the submitted commit exists in the main repository before
`ticket.submit`. A failed fetch is an infrastructure `attempt.fail` with
explicit evidence; the absent commit is never recorded, so the next repair's
worktree cannot be created from a sha the repo has never seen.

**Launch failures block visibly, not silently.** Two consecutive agent-launch
failures on one ticket (poisoned base commit, clone or checkout failure)
pause its claims: no further attempts burn, and a `launch_blocked` high
decision in `codic blockers`/`codic decisions` (`"launch_blocked": true` in
`codic status`) carries the last error and the repair action. `codic launch
clear <id>` re-enables claims after the environment is fixed; a successful
launch resets the streak on its own.

**Repeated attempt failures pause dispatch, visibly.** An attempt failure
recorded as non-substantive returns the ticket to `proposed` with the
contract untouched — so the next tick would relaunch the identical prompt
into the identical failure (a protocol loop, or a worker correctly refusing
an unsatisfiable acceptance criterion). Three consecutive non-substantive
failures on the same contract digest stop the ticket's dispatch and open an
`attempt_loop` high decision naming the last repeated reason
(`"attempt_loop": <count>` in `codic status`). Amending the contract
restarts the chain — a new digest is a different question; a successful
submit clears it; `codic attempts clear <id>` re-enables an unchanged
contract when the operator knows the retry is now reasonable. Substantive
failures are unaffected: they follow the existing bounded escalation.

**Route variants are verified, not trusted.** A model route may name an
explicit reasoning variant (`openai/gpt-6.1-sol#high`), and some interactive
agents silently ignore it and run at the model default. When
`[coding_agents.<kind>].variant_probe` is configured, the runner asks the
deployment what variant each live session actually recorded (placeholders
`{name} {cwd} {repo} {model} {requested}`; empty or `unknown` answer until
the first assistant message exists). One verdict per session; a mismatch
journals `model.degraded` and marks the ticket and agent in
`codic status` (`"model_degraded"`) and `codic agents`, so degraded
specialist work is visible instead of indistinguishable from a healthy run.
The probe is best-effort by design: five unanswered or failing attempts drop
it for that session, and no probe result ever blocks engineering.

**A live worker's lease does not expire under it.** The lease is renewed
automatically while a session is proven alive: the runner heartbeats the
ticket (third-of-TTL windows, deduplicated into the journal), and headless
workers renew from a thread around the agent call. `[harness].lease_ttl_secs`
makes the window configurable for legitimately multi-hour gate sequences.
If a lease is nevertheless lost mid-session and the agent's clone holds a
commit that no submission references, the runner journals `work.orphaned`
with the sha, worktree and lost epoch before retiring the intent - visible
in `codic status` (`"orphaned_commit"`) and as a `work_orphaned` high
decision. Completed work becomes an operator choice, never an invisible
commit.

## Priority classes

Priorities are optional named classes mapped to integers. Higher values run
first; the default class is `normal`. Configure them in `capacity.toml`:

```toml
[priority]
default = "normal"
[priority.classes]
low = -100
normal = 0
high = 100
urgent = 1000
```

`codic ticket add` and `codic ticket amend` accept a class name or an integer.
Priority changes are journaled and apply to future claims, reviews, approvals
and integrations; an active worker is never preempted.

Selection uses the effective priority: a ticket inherits the highest declared
priority of every unfinished ticket that transitively depends on it. Urgent
downstream work therefore accelerates its prerequisites. Equal effective
priorities are FIFO by creation sequence. Priority never makes blocked work
eligible and never bypasses dependencies, resource restrictions, reviewer or
approver independence, policy or spending authority.

`codic status`, `codic board` and `codic ticket show` expose both the declared
and effective priority. The planner assigns a class to each proposed ticket
based on its value to the current milestone or project acceptance.

## Execution profiles

Execution profiles are maintainer-configurable model capability tiers per
lifecycle stage, independent of priority. Priority orders work that is
eligible; a profile decides which models are eligible to implement, review
and approve a ticket. Configure them in `capacity.toml`:

```toml
[profile]
default = "standard"
max_escalations = 1        # bounded upgrades per ticket, lifetime

[profile.classes.standard]
implementation = ["impl"]  # first listed is preferred
review = ["rev"]
approval = ["app"]
escalate_to = "deep"       # optional; absent ends the chain

[profile.classes.deep]
implementation = ["frontier", "impl"]
review = ["frontier", "rev"]
approval = ["frontier"]
```

Each stage list is both the eligibility bound and the preference order. An
omitted stage keeps the role's own model list unchanged. A profile can only
narrow role configuration: unknown profile names, unknown stage keys or
models that are not configured fail closed at load and at assignment.

- Concurrency limits charge the stage that is executed, not the ticket's
  label: a claim is always the implement stage, so implementing a
  review-typed ticket (contract kind `review`, role `reviewer`) consumes
  the implementer pool, never the single reviewer slot the genuine review
  dispatch needs (issue #173). The ticket role still bounds eligibility:
  profiles, model selection and stage separation stay keyed on it.
- Tickets declare a profile at creation (`codic ticket add --profile deep`).
  The planner assigns one per ticket from technical complexity, correctness
  risk and required expertise, defaulting to `standard`.
- The controller enforces eligibility mechanically at every stage: claim,
  reviewer/approver launch, verdict and approval. An explicitly named model
  outside the profile is refused. If no profile-eligible model is usable
  (provider outage, quota, spend refusal, concurrency limit or family
  separation), the work holds instead of silently downgrading to a model
  the ticket does not trust.
- Escalation is opt-in per profile (`escalate_to`) and bounded per ticket
  (`max_escalations`). Only substantive failures escalate: reviewer or
  approver rejects, and work-product attempt failures such as "agent
  produced no changes" or write-scope violations. Provider errors, quota
  exhaustion, lease expiry and other infrastructure failures never change a
  profile. Every escalation is journalled with cause and reason and applies
  to future stages only; an active worker keeps its model.
- Maintainer reassignment (`codic ticket profile`, `codic ticket amend
  --profile`) is prospective, never fences an active lease, and supersedes
  automatic escalation.
- Profiles never override dependencies, resource restrictions, reviewer or
  approver independence, policy or spending authority.

`codic status`, `codic board`, `codic ticket show` and the generated ticket
files expose the declared profile, the effective profile (escalated or
declared) and the escalation count with its reason.

## Laws, policy, authority, budget

Laws are versioned files. Mechanical laws are enforced by code and fail closed
on an unknown rule; no LLM interprets them. `max_attempts` bounds unsuccessful
repairs (a failed attempt, a rejected review/approval, a failed merge), not
lifetime dispatches.

```
codic law list | codic law apply --op-id L1 | codic law history
```

`policy.toml` holds standing grants (default deny):

```toml
[authority]
spend_classes = ["prepaid"]     # metered classes runnable without asking
[amendment]
auto = "in_scope"               # none | in_scope | all
scope_files = ["src/*"]
[budget]
metered = "allow"               # deny | allow standing metered spend
cap_claims = 10                 # 0 = uncapped; else max concurrent metered claims
```

A metered model needs its cost class granted AND the metered budget enabled;
`cost = "unknown"` is never treated as free. Concurrency, provider quota and
the monetary budget are separate limits. `codic policy` shows the loaded policy.

### Spend caps

Standing authority says a class MAY run; a cap says an assignment MAY spend
only so much. Caps live in `policy.toml` and are bounded, auditable and
revocable without enabling paid spending for the rest of the fleet:

```toml
[budget]
metered = "allow"
require_cap = true              # metered claims refuse unless a cap matches

[budget.caps.t24_glm]
ticket = "24"                   # any of ticket/profile/models; unset = any
profile = "glm_24"
models = ["glm_plan"]
limit_usd = 5.00                # and/or limit_tokens
window = "assignment"           # assignment | ticket | day
on_exhaustion = "stop"          # stop | quarantine | refuse
allow_unknown = false           # refuse when no cost reader exists
```

At claim the selected model's `est_usd` (capacity.toml) is reserved against
the matching window instance: an exhausted cap, or an estimate above the
remaining budget, refuses admission. While the assignment runs, the runner
records actual cost and tokens from the harness (OpenCode sessions, keyed by
the attempt's unique clone directory — never from agent output); maintainers
of other harnesses record real spend with
`codic budget spend <key> --usd 1.20 --op B1`. Crossing the limit marks the
instance exhausted and the cap acts: `stop` ends the agent session and fences
the attempt (a protocol failure: no verdict, no escalation), `quarantine`
additionally fences the ticket until a maintainer resumes it, `refuse` blocks
only the next admission. Reservations release automatically when the claim
ends; an assignment-window instance closes with it. The board shows every open
instance with spent/limit; `codic budget list` shows caps and instances.
Unknown or unreadable cost fails closed: admission refuses unless the cap
sets `allow_unknown = true`.

## Objectives, milestones and planning

Ticket progress is derived from done (accepted+integrated) work, so it is
idempotent. A done-ticket count is not milestone acceptance. Declare acceptance
commands on a milestone to require an independent acceptance gate:

```toml
[[objective]]
id = "m1"
title = "First milestone"
tickets = ["T1", "T2"]
kind = "milestone"
acceptance = ["python3 -m pytest -q", "python3 -m app --selftest"]
resources = []                  # optional contested resources, e.g. ["gpu"]
role = "integrator"
max_attempts = 3
# acceptance_timeout = 7200     # seconds per command; default: [integration]
                                # timeout_secs. The effective bound is recorded
                                # in the gate evidence, so a killed command is
                                # self-explanatory (#144).

[[objective]]
id = "project"
title = "Ship the product"
kind = "project"
deps = ["m1"]
spec = "SPEC.md"
acceptance = ["python3 -m app --end-to-end"]
role = "integrator"
```

When every linked ticket is done, the controller creates one gate ticket
(`kind = "acceptance"`) at that boundary. It snapshots the integrated revision
in an isolated clone, runs the pinned commands in a detached supervisor, and
records the evidence. Only then does it launch a temporary `integrator` agent in
that same clone. The agent inspects the integrated product, executable entry
points and operator workflows, and decides. Long commands and gates do not block
unrelated scheduling. A project gate is created only after its dependency
milestones are accepted, and its agent assesses the original SPEC plus
end-to-end evidence.

Objectives may declare `resources`. Acceptance then uses the same reservation,
drain, acquire, execute, restore, health-verification and release lifecycle as a
validation window. A contested resource keeps the gate pending until admission
is safe; unrelated work continues.

Acceptance is independent of the ticket count: `met` requires a gate accepted
at the current scope. `scope_digest` covers linked contracts, acceptance
commands, the SPEC contents (not merely its path), and accepted dependency
gates, so new or amended work or a changed SPEC invalidates an old acceptance.
Acceptance evidence and the integrator decision are bound to the exact commit.

A rejection cancels the gate and the integrator proposes corrective tickets
through the normal proposal/authority path. The controller does not recreate a
failed gate for the same scope; planning fires once with the failure evidence
and, after a planner trigger has already been attempted, `codic blockers`
reports `acceptance_failed`. A new gate opens only after
corrective work changes the scope. `max_attempts` bounds repeated failures of
the same acceptance question (the current scope digest): successful gates
never consume the budget, and amended criteria are a new question with a
fresh budget. Acceptance gate tickets are not amendable and cannot be
created by proposals; the controller owns them.

```
codic objectives
codic plan status          # exhausted? needs_planning? last signature
codic plan apply --file proposals.json   # planner/architect proposal
codic plan trigger --op-id P1            # acknowledge an exhausted state (loop guard)
```

A proposal (`{"add":[...], "amend":[...]}`) is validated for dependency
existence, acyclicity and write-scope conflicts. A maintainer may propose
anything; a planner is auto-accepted only within standing amendment authority,
else the out-of-scope items are refused for a maintainer. Planning is triggered
only on genuine exhaustion (no claimable and no active work) and only once per
distinct state. The planner prompt requires integration tickets, executable
entry points, operator workflows, milestone acceptance commands and one project
gate; `codic boot` writes those objectives when it bootstraps a new project.

## Integration gates

Only the deterministic runner integrates into the protected branch. Approval
does not publish anything. For each `merge_ready` ticket the controller:

1. re-checks that review and approval bind the exact commit, contract and
   evidence;
2. records merge intent;
3. clones the current target HEAD into an isolated merge checkout;
4. constructs a tentative merge there;
5. runs the configured gates in that tentative merged tree;
6. creates the merge commit and checks the target HEAD is still the base it
   verified;
7. publishes with an atomic compare-and-swap update, then verifies the target
   contains the commit and marks the ticket `done`.

```toml
[integration]
branch = "main"
gates = ["python -m pytest -q", "python -m app --smoke"]
submission_gates = ["python -m ruff check", "python -m mypy"]
timeout_secs = 300
```

`submission_gates` is the fast, deterministic subset (lints, format checks)
the harness re-runs on the committed tree at submission, attesting the
result and the exact commit into the evidence. A worker's own run log is
written while it works and can silently describe a pre-edit tree; an
attested gate that fails stops the submission before review, approval and
an integration cycle are spent on it (#148). Expensive gates stay at
integration. With `submission_gates` unset the pre-submit check runs the
whole `gates` list: a gate can never be first executed after review and
approval were already spent (#156). Name a fast subset here when some
integration gates are slow (test suites, GPU builds). Every implementer
and repair prompt also lists the `gates` commands as a pre-submit
obligation, so the worker runs them itself first.

Gates are project commands, not language-specific. They run with the isolated
checkout as the working directory and a per-command timeout. A conflict or
failed gate aborts the tentative merge, never touches the target branch, and
stores the output as content-addressed evidence. The ticket then enters
`integration_conflict`: the accepted commit, review, and approval are kept,
and no implementation attempt or repair is charged. The runner (or a
maintainer with `codic resolve`) launches a resolver into an isolated
worktree under `.codic/state/recoveries/`; the
resolution must carry both parents, stay inside the ticket's write scope plus
the conflicting paths, and contain no conflict markers. It earns a fresh
focused review and approval (the resolver may not certify its own
resolution), then merges through the same gates and compare-and-swap. If the
defect is real, `codic resolve escalate` charges one repair and returns the
ticket to implementation with the conflict evidence. Recovery rounds are
bounded separately from repair; a fourth unresolved round raises a visible
`integration_unresolved` decision instead of looping. An infrastructure
failure of the merge machinery itself is retried operationally and never
recorded against the ticket. A HEAD change during verification discards
the tentative result and the next pass re-evaluates against the new HEAD.
Merge work is serialized per target branch. Publishing never leaves a
checked-out copy of the target behind: every registered worktree holding the
target branch is examined under the merge lock — a clean checkout is advanced
to the published merge, one with uncommitted tracked changes refuses the
publish with a `checked_out_and_dirty` operational blocker (retried, never
charged, never silent). A restart after a publish but
before `done` reconciles from actual Git history and does not merge twice.

**2026-12-12 (#237, issue #236): the resolver pane starts on a clean tree.**
Interactive agents refuse to start in a tree with an in-progress merge -
the live fleet proved it: `int-t26` died at launch
(`agent-start: Timeout ... interactive_ready=false`) while the journal
showed a live resolver lease, and `git merge --abort` in the same dir
fixed it in seconds. `Runner._recover` now aborts the probe merge and
resets the index before `agents.start`, then writes `RECOVERY.md` naming
the target, the implementation commit, the exact first command
(`git merge <impl>`) and every conflicting path; the prompt's tail tells
the resolver to read the brief and run the merge itself as its first act.
The brief is git-excluded via `git rev-parse --absolute-git-dir` - the
ticket's own git dir, which a linked recovery worktree keeps as a pointer
file elsewhere, so writing to `<tree>/.git/info` (the ops hunk) misses
whenever `.git` is not a directory - and it can never be swept into the
resolution commit by the resolver's `add -A`. The guarantees are
untouched: finalization still
refuses unresolved conflicts, validation still requires both parents, and
the resolution still earns a fresh focused review and approval (subject to
the #243 mechanical carry-forward below). The
`Local ops patch 2026-12-12` hunks in the fleet's `lib/codic/runner.py`
are droppable after this ships.

**2026-12-12 (#243, maintainer ruling): review pairing follows integration
deltas.** A conflict-resolution delta is new authored work, but pairing was
bound only to the original implementer - the live fleet reviewed T17's
resolution (`d5fca7`) and approved it from the SAME model family that
authored it, mechanically satisfying a rule that never looked at the delta.
`policy.toml` gained `[pairing] scope = "implementation" |
"implementation+deltas"` (default `implementation`; the fleet's enforcement
request is to set `implementation+deltas` on rollout). Resolution
submission now records durable
provenance: the resolving model, its family, and whether the delta is
SUBSTANTIVE. That call is computed from git by `codic resolve submit`
itself, never asserted by a worker: the two accepted sides must AUTO-MERGE
CLEANLY (`git merge-tree --write-tree`) and the resolution's tree must
equal that auto-merge tree modulo whitespace. A clean auto-merge is
precisely the case where neither side's authored lines were touched, so
the prior independent review stays valid; ANY content conflict - dropping
a target line, keep-impl over a target deletion, rewriting a file outside
the conflict, or "resolving" a whitespace clash on a line the
implementation rewrote - is resolver adjudication and reads SUBSTANTIVE
(the same applies to any git failure or unknown object). With the
knob on, the delta author's family joins the parties a reviewer or
approver must differ from - for substantive deltas at dispatch and at
verdict submission, and for every delta at approval - and the focused
review names the delta author in its brief. A mechanically-unchanged delta
carries the prior independent verdict forward (no wasted review round);
its approval binds explicitly to the
carried review revision and still cannot come from the delta author's
family. Gates run either way. Projects without the knob keep the pre-#243
flow. One operator consequence: a project whose only approver-capable
family is the delta author's will HOLD the approval (the #231
"leaves no approver family" blocked-note) instead of letting the author's
family bless its own delta - provision an independent approver family.

## Resources and validation windows

External resources (a GPU, a shared inference service, a device) are managed by
Codicil, not by agent scripts.

```toml
[providers.local]
depends_on = ["svc"]          # every model on this provider holds svc

[models.m]
provider = "local"
depends_on = ["svc"]          # optional model-specific dependency

[resources.svc]
capacity = 4                  # shared service: four concurrent holders

[resources.gpu0]
exclusive = true
drains = ["svc"]              # suspend svc admission; wait for its holders
recovery_deadline_secs = 300
[resources.gpu0.hooks]
pre_exec = ["systemctl stop svc"]
restore = ["systemctl start svc"]
health = ["curl -fsS http://127.0.0.1:9000/health"]
```

A worker reserves its role's `resources`, the ticket's `--resource` entries,
and the resources its model/provider depends on, atomically with the claim.
Shared capacity is ordinary concurrency; `exclusive` means one holder.

A validation window is a ticket whose workload is executed by the supervisor,
not by an agent:

```bash
codic ticket add GPU-7 --role validation --kind validation \
  --resource gpu0 --workload 'bash tests/device_validation.sh' \
  --accept 'validation exits 0'
```

On claim it drains the configured dependencies (no new dependent model work),
waits for existing holders to finish (non-preemptive; workers are never
killed), acquires the device, runs exactly the pinned workload, restores the
service, and verifies health before the device is freed and dependent
scheduling resumes.

**A window runs exactly once; a reviewer judges the result.** The captured
output - exit codes, stdout/stderr, restoration status - is stored as ticket
evidence and the ticket goes to review whether the scripts passed or failed.
There is no retry loop: the runner never re-runs a window because it disliked
the output. An independent reviewer (then approver) reads the full WINDOW
RESULT and decides what it means - the script's exit code is data, not a
verdict. Accept closes the ticket (including when the acceptance expected the
"failure"); reject sends the ticket back with concrete findings, and the
window runs again only after that repair, once. Every `window_fail` also
records the failing phase (`pre_exec`, `workload`, `restore` or `supervisor`)
in the journal.

One detached supervisor owns the whole sequence and restoration is
unconditional, so a stopped service is restored even if the controller exits or
is killed after shutdown. If the supervisor dies or its deadline expires, the
reconciler attempts the configured restoration; only unverifiable restoration
quarantines the resource.

A drain wait is never silent: a window drain-blocked beyond 60 seconds opens a
`drain-block:<ticket>` decision naming the resource and its holders (issue
#177). And a holder cannot outlive its session: reconciliation releases ledger
holders whose session is gone and whose ticket has moved on - a restart
between worker start and end used to leave a permanent, invisible block on
every window draining that resource - while a holder the ticket still assigns
(live, starting, or lease-bounded) is never swept.

The retry-loop guards remain as the backstop for reviewer-driven re-queues
(issue #178): when a rejected window fails again, consecutive failures on the
ticket back off exponentially (30 s doubling to a 15-minute ceiling) - the
dispatcher holds the ticket during the backoff and says so in its blocked
report - and five consecutive failures hold the ticket outright and open a
`window-fail:<ticket>` maintainer decision. A successful window clears the
streak, and reconciliation clears the streak and resolves the decision when
the ticket reaches a terminal state.

For devices whose workload needs a prepared precondition - an active run
pointer, a loaded model - the resource can declare a cheap `pre_claim` hook
(issue #186). The runner runs it before claiming any window ticket that
requires the resource; when it fails, the ticket stays proposed with a blocked
note naming the cause, and nothing is claimed, drained, or counted. Prepare
the precondition and the ticket dispatches on its own - no maintainer race
after every resume.

No hold stays silent (issue #185). Three mechanisms close the gaps that made a
fleet look idle with eligible work and no journal explanation:

- An attempt-loop pause is bound to the contract digest it was earned on.
  Amending the contract re-opens dispatch on the next tick, as the decision
  text always promised; before this, an amended ticket stayed paused forever
  and only `codic attempts clear` could recover it.
- An approval_ready ticket whose approver model cannot be selected for more
  than one tick opens an `approver-capacity:<ticket>` decision naming the
  ticket and the cause (no capacity, or a provider resource unusable); the
  decision resolves when the approver dispatches.
- Reconciliation lifts automatic window drains whose ticket no longer holds a
  lease - a drain whose window finalized without its completion event is a
  ghost, and a ghost drain silently starves every consumer that depends on
  the resource. Lifted drains are reported as `drains_lifted`.

Dispatch honors `independent_of` (#231, 2026-12-12): under
`strict_family_separation` the reviewer/approver dispatch used to exclude
the implementer family AND (for approvers) the reviewer family no matter
what `[roles.*] independent_of` said. With two families that is
unsatisfiable - sol-authored work forces the review to the other family,
then no family remains for the approver and the ticket is held forever
while the `approver-capacity` decision blames capacity (live: T26 at
approval_ready; the CAP workaround `independent_of = ["implementer"]`
relaxed only the verdict-time guard, not dispatch). Selection now excludes
exactly the families of the parties the role's `independent_of` names,
matching the verdict-time rule: `["implementer"]` lets the approver use
any other family, `[]` permits same-family selection, and a genuinely
unsatisfiable union still holds - but the decision now says "no approver
model family can satisfy strict family separation" with config actions
(third family, relaxed `independent_of`, `[pairings]` permit) instead of
misdirecting toward capacity. The fleet's local patch in
`.codic/lib/codic/runner.py` ("Local ops patch 2026-12-12") can be
dropped on the next pull.

Decisions opened by these operational producers are owned by their producers
and resolved when their own condition clears; `blockers.sync` auto-resolves
only the decisions it computes itself.

`codic resource resume` on a quarantined resource does not clear the unsafe
state. It launches `restore` + `health` under a fresh supervisor; the resource
frees only on a verified result, otherwise it stays quarantined. A drain
without a quarantine is lifted immediately.

Device commands live in the approved contract and capacity hooks; agents do not
execute them. This is an operational fence, not a sandbox: a host shell can
still run arbitrary commands, so credentials and permissions remain the
isolation boundary.

```
codic resources
codic resource drain gpu0 --op-id D1     # suspend admission
codic resource resume gpu0 --op-id R1    # lift a drain; verify a quarantine
```

## Human decisions, operational state and notifications

`codic doctor` reconciles leases and reports projection drift plus the recovery
picture: human decisions, operational state, objectives, `needs_planning`, and
quarantined resources.

```
codic doctor
codic blockers        # actionable human decisions only
codic decisions       # journal new/cleared decisions, then list live ones
codic decide <id>     # act on one decision; legacy list index still accepted
```

Operational conditions are not human decisions. If the fleet has a planner
trigger pending for the current exhaustion signature, or corrective integrator
work is still active, the condition is reported as `operational` in `doctor`
and does not page a human. `blockers` contains only what the controller,
planner, integrator or an authorized fallback cannot resolve.

Decisions are journaled when first observed and resolved when the condition
clears, so they survive restarts. Each has:

- stable `id` (`dec-<kind>-<digest>`), not a list position;
- `severity` (`critical`, `high`, `warning`, `info`);
- `created_at`, `generation`, `subject`, `reason`;
- `tickets`, `resources`, `evidence` and available `actions`;
- `acked_at`/`ack_action` when an operator invokes `codic decide`.

`codic decide <id>` only acts mechanically on a resource quarantine (start
verified restore) or a ticket quarantine (clear it, requeue if needed). Every
other decision is acknowledged and prints the exact operator action. Underlying
maintainer actions (`resume`, `requeue`, `amend`, `policy`, `law apply`,
`resource resume`, `plan apply`) are normal journal events.

### Optional notification hook

Configure a command in `capacity.toml`:

```toml
[notifications]
command = "notify-send codic"
timeout_secs = 30
```

The runner sends new human decisions, critical resource incidents and project
completion as one JSON object on the command's stdin:

```json
{"event": "decision", "decision": {"id": "dec-quarantine-...", "severity": "critical", "reason": "...", "actions": [...]}}
{"event": "resource_incident", "decision": {...}}
{"event": "project_completion", "objective": "project", "gate": "gate-project-1", "commit": "<sha>"}
```

Delivery is detached and bounded; a missing, failing or timed-out command never
blocks or fails the fleet. A durable notification intent is written before launch, so the same
event is not sent twice across restart. This is at-most-once: a crash after the
intent may lose one notification, never duplicate it. There is no daemon,
external service or provider-specific integration.

Unrelated work continues while a human decision remains open.

Maintainer verbs remain explicit: `codic amend`, `requeue`, `hold`, `resume`,
`cancel`, `law apply`, `policy`, `plan apply|trigger`, and `resource resume`.

## Migration (V1 → V2)

Migration is explicit and reversible; it never imports live V1 state and never
writes the journal until you apply. Keep your own V1 backup.

```
codic migrate --from v1-export.json          # dry run: report + proposed adds
codic migrate --from v1-export.json --apply  # import as a maintainer proposal
```

Finished V1 work is skipped (V2 needs real evidence for `done`); dependencies on
already-done V1 work are dropped as satisfied; dangling deps are reported.
Re-running finds nothing new to import. To reverse an import, cancel the
imported tickets.

## Backends

`[harness] backend = "mock" | "herdr"`. Mock runs workers as real subprocesses
(the deterministic tests). Herdr runs each worker as a real process in an
explicit pane inside a dedicated Codicil workspace, never the focused pane.
Every tab is labelled with what it runs - `T41 implement: <title>`,
`T41 review @d0722630`, `gate-m1-1 acceptance: …`, `T41 resolve: <title>` - so the tab
strip is the operator's live board and never a row of bare numbers:

```toml
[harness]
backend = "herdr"
herdr_session = "codic"     # a named session; never the operator's default
workspace = "codic"
```

Demonstrations: `python3 scripts/demo_herdr.py <session>` (real Herdr panes on a
disposable git project) and `python3 scripts/demo_pilot.py` (deterministic
end-to-end exercising the operator surface).
