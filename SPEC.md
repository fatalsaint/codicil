# Fleet Spec: a state architecture for agent-built software

Status: draft 3, 2026-11-14. Draft 1 was reviewed by a live fleet's orchestrator;
six findings, five accepted as filed, one accepted with a partial disagreement
(exclusive per-line Law ownership instead of blanket maintainer ownership, 5.1).
Draft 3 generalized the spec for open-source release: the reference deployment,
a local-inference fleet on consumer AMD silicon, is cited throughout as "the
reference fleet", and its instantiation annex was removed.
Sources: StrongDM Software Factory (factory.strongdm.ai, Principles and Techniques pages),
Simon Willison's writeup of 2026-02-07, strongdm/attractor specs, and two years of
postmortems from a production agent harness.

---

## 1. Purpose

This spec defines the state layer for a fleet of coding agents that build software
with bounded human review. It is deliberately not an agent loop, not a task runner,
and not a prompt library. It answers exactly three questions:

1. What must an agent read when it starts, so that a fresh session can act correctly
   without inheriting a transcript?
2. Where does current truth live, so that a superseded ruling can never be mistaken
   for an active one?
3. What decides whether work is accepted, so that the party producing a result is
   never the sole party judging it?

The design goal, in one line: **a fleet agent's boot reading is small, bounded,
and the whole of its orientation: L0 plus its role's skill set; everything else
is expanded on demand by id.**

This spec is repo-agnostic. Section 9 says what transfers unchanged, what each repo
must supply, and how to check conformance.

## 2. Non-goals

- Not an agent framework. Any harness that runs named, promptable sessions qualifies
  (Herdr, tmux, tmux-like multiplexers, container-per-agent, plain process supervision).
- Not a scheduler. Ticket ordering is the orchestrator's judgement, constrained here
  only by dependency and resource rules.
- Not a replacement for gates, CI, or numerical validation. It defines who runs them,
  what they may read, and how their results become state.
- Not about model selection. The role-to-model mapping is a per-repo binding (9.2).

## 3. The failure this fixes

Observed on a real fleet, measured 2026-11-12:

| artifact | size | approx tokens |
| --- | --- | --- |
| handoff brief | 1,169 lines / 64 KB | 16k |
| append-only notes ledger | 429 lines / 174 KB, 292 entries | 43.5k |
| generated board | 312 lines | 5.5k |
| all tickets | 12,944 lines | ~238k |
| evidence tree | 29 GB | not readable at all |
| dispatch prompts and agent transcripts | one implementer session compacted at 207K tokens (orchestrator report, 2026-11-12); the dispatches feeding it were re-pasted briefs | exceeds the working window |

The orchestrator's mandatory boot reading was ~60k tokens before touching a ticket.
Superseded rulings, corrections, and corrections-of-corrections sat in one
append-only log at equal weight; 19 entries contained the word "supersedes", so
supersession happened by accretion, not by edit. The runbook itself carried 23
references to a harness generation that had been deleted. The agent was not losing
its mind. It was being handed a pile with no zoom levels and no way to tell law
from history, and then asked to reason.

Every mechanism in sections 4 through 8 exists to make one or more rows of that
table impossible.

## 4. Core model

### 4.1 Roles

A fleet has exactly these role classes. Names are stable across sessions.

| role | duty | may write |
| --- | --- | --- |
| maintainer | human. Owns goals, gates, and this spec's per-repo bindings | everything |
| orchestrator | Decomposes goals into tickets, admits work, owns exclusive-resource windows, publishes state | tickets, its own operational law lines (5.1), ledger |
| architect | Turns a product need into a ticket contract. Writes no code | tickets |
| implementer | Makes an authorized ticket's tests pass, inside the ticket's declared file list | its worktree |
| reviewer | Independent read-only judgment of a change against contract, tests, risk | evidence only |
| approver | Final accept/block. The only role that moves a ticket to done | ticket state |
| supervisor | Dumb daemon that runs long device/build jobs detached from any agent session and wakes named agents on completion | its own log files |

Hard rules:

- R1. No agent writes its own acceptance. The implementer emits evidence; the
  reviewer reads it; the approver moves state. One role, one hat, per ticket.
- R2. Every pane, session, or process that represents a role has a stable name
  (`orchestrator`, `impl1`, `arch1`, `rev1`, ...). Addressing an agent by pane id,
  tty, or pid is prohibited in every script and every dispatch prompt, because
  layout changes silently break wake paths.
- R3. The orchestrator is stateless across sessions by construction. Its boot
  procedure (6.1) is the only legitimate way to become oriented. "Continue from
  where we left off" with a transcript attached is an anti-pattern this spec
  forbids for routine operation.
- R4. Operational knowledge belongs to roles, not to sessions. Each role has a
  declared skill set (4.4) that is part of its boot reading. A lesson that must
  be re-derived every session because it lives in no skill file is a defect in
  the skill layer, not a cost of statelessness.

### 4.2 The state pyramid

Three zoom levels for state. An agent boots at L0 plus its role skill set (4.4)
and expands downward by id, never sideways.

**L0, the law file (`STATE.md`).** The orchestrator's orientation file, read
together with its role skill set (4.4). It has two sections with different
editors and different budgets:

- `## Law`: curated, edited in place. Current rulings only, each citing the
  ledger entry that created it (`[L187]`). When a ruling changes, the line is
  edited here and the superseded text is appended to the ledger (6.3). Before
  proposing a new law line or invariant, grep the ledger's supersede chain:
  the rule may have been tried, kept, and retired already, and re-proposing
  it re-litigates a scar someone paid for. A
  law line is a self-contained imperative addressed to a role, **including the
  clause that names its own misreading**. Compressed law that can be followed
  in the letter and violated in the purpose is worse than no law: the agent
  satisfies the check and burns the resource anyway. The delegation rule is
  the test case. "Implementer subagents cost nothing local; a plain task
  subagent takes a slot" is only load-bearing with the trap stated: `task` is
  the default role and it is local, so an unnamed delegation burns the slot.
  A ruling that cannot carry its counterexample in a few lines is not law; it
  is a skill (4.4) or a gate. Each line carries exactly one owner class, and
  only that class edits it (5.1).
- `## Census`: generated. Queue counts per state, gate rows with live numbers
  and pass/fail, the critical path as ticket ids with one line each, resource
  state including named holders (window open/closed, engine up/down, resource
  held by a maintainer experiment), and the fleet roster with pane names and
  wake registrations. Summary-shaped: counts and critical path, never
  per-ticket rows, which belong to L1. Regenerated by the board tool (5.7).
  Tools never rewrite `## Law`; humans and the orchestrator never hand-edit
  `## Census`.

**L1, the board (`BOARD.md`).** Generated. One row per ticket: id, role, worktree,
one-line question, state, age. Budget: 8,192 tokens. The board tool must parse
every ticket that exists, including legacy prose tickets, and must fail loudly on
a ticket it cannot parse rather than rendering `?`.

**L2, full detail.** Tickets, evidence directories, logs, transcripts. Expanded by
id, on demand, by whoever needs it. No budget, because nothing boots on it.

Budgets are enforced per section by the generator, which exits nonzero on any
violation and the fleet stops until it is compressed: Law 2,048 tokens, Census
1,024, L1 8,192. Census gets its own budget rather than an exemption, because
being generated it cannot accrete prose but it can still grow rows. A budget
nobody checks is a suggestion.

### 4.3 Law and ledger, separated

Two files, opposite write rules:

- **The ledger (`NOTES.md`)** is append-only forever. Every ruling, measurement,
  correction, incident, and reversal lands here with a UTC timestamp and a
  monotonic entry id. Entries are never edited. A superseding entry names the id
  it supersedes. This is the audit trail; it is also the source that L0 Law cites.
- **The law file (`STATE.md` `## Law`)** is rewritten in place. It contains only
  rulings that are true right now. Its correctness criterion: a fresh
  orchestrator that reads L0 and its role skill set, and acts on them alone,
  acts correctly.

The failure mode this splits: an append-only log makes "the arena change broke
block parity" and "block parity is fixed, ticket 61 closed" sit 200 KB apart at
equal weight. Under this spec the second event edits the law line and appends the
first to the ledger's superseded history. The fresh agent never reads the dead
ruling unless it expands the citation.

### 4.4 The skill layer

L0 alone is not the whole boot reading, and a spec that pretends otherwise just
moves the failure into re-deriving lessons every session. What makes a working
loop work is mostly not law-shaped knowledge. It is position/payload-length
arithmetic, chunk-boundary confound structures, cross-path pairing rules:
operational knowledge that belongs to a role, not to a ruling and not to a
session. It lives in skills, one declared set per role, loaded at boot after L0
and before any ticket (6.1).

The line between law and skill:

- Law is a ruling. It changes when policy changes, it has an owner, it cites
  the ledger. "Admission to the device is marker presence, never a free-memory
  floor."
- A skill is operational knowledge. It stays true across rulings, it is bound
  to a role, it cites measurements and worked examples. "At 2,048 rows per
  expert the MoE tile is launch-bound; here is the arithmetic and here is the
  window that proved it."

A law line that reads like procedure is misplaced: move it to the role's skill
set. Skills are a per-repo binding (9.2), not a fourth zoom level. The pyramid
zooms on state; skills attach to roles. Each role's skill set is one declared
file with a budget that `codic check` enforces (I12). A skill that no boot loads
is dead prose; a lesson that every session re-derives is a missing skill, and
writing it down is itself a ticket.

## 5. Artifacts and formats

### 5.1 `STATE.md` (L0)

```markdown
# STATE — <repo> fleet
Generated census at <UTC stamp>. Law section is curated; edit in place,
cite the ledger entry, append the superseded text to NOTES.md.

## Law
- [L187] Gates are law. bench-gate.sh is hash-pinned; never relax it, and
  never quote a pass that did not come from it, including any rate from a
  profiled run, which is the misreading that flatters. (maintainer, 2026-11-08)
- [L203] Admission to the device is engine presence and window state, never a
  free-memory floor: a floor once admitted a build with 350 MiB spare against
  an engine pinned at 89 GB and hard-killed the box, so "memory looked fine"
  is never grounds to override the check. (orchestrator, 2026-11-06)
...

## Census
generated below by <board-tool>; do not edit
```

Format rules for Law lines: imperative, addressed to a role, carrying a ledger
citation and an owner tag. Ownership is exclusive per line, and the classes are
by subject: maintainer owns goals, gates, role authority, and anything touching
this spec; the orchestrator owns operational law (admission, window policy,
dispatch). A line's owner never changes without a maintainer decision, and the
orchestrator proposes maintainer-class changes as ledger entries, never as
edits. Blanket maintainer ownership of all Law was considered and rejected: it
either stalls daytime operations or turns the human into a rubber stamp, and a
stale Law file is the disease this spec treats. A law line without a citation,
an owner, or its counterexample clause is a conformance failure. More than ~25
law lines, or any line that needs more than four prose lines to carry its
counterexample, signals something being memorized instead of decided: compress
it, move it to a skill, or promote it to a gate.

### 5.2 `BOARD.md` (L1)

Generated table, one row per **active** ticket, grouped by state directory.
Columns: `ticket | role | worktree | question | age`. Done tickets render as a
single count line, not rows: the board budget covers the working set, and
cumulative history must never starve it (a 177-ticket fleet hit 8165/8192
tokens doing it the old way). State is the directory a ticket file
lives in; the board is derived from directories and never edited by hand.

### 5.3 Tickets (L2)

One file per ticket, in a state directory (`ready/ doing/ review/ reviewed/ held/
blocked/ done/`). Moving the file is the only state transition. Retired tickets
move to `archive/`, outside `queue/`: never rendered, never enforced, but its
ids stay spent forever (I4). Frontmatter is
required and machine-parsed:

```yaml
id: 61
title: restore block-parity per-token path
role: implementer            # who may work it
worktree: work/wt/61-parity
engine: cloud                # local | cloud, for budget accounting
model: claude-opus-4-1       # stamped by dispatch --send from the roster; feeds I15
attempts: 0                  # machine-managed: reject rounds (I19), reset by an accept
reviews: 0                   # machine-managed: verdict count, orders verdict files
blocks: 0                    # machine-managed: blocked rounds (6.6), reset by done or an answered escalation
files:                       # write scope; exceeding it is a review rejection
  - src/engine/block.rs
deferred_files:              # paths deliberately left to another ticket (I13);
  - src/engine/arena.rs (since 2026-11-16: ticket 62 owns it)
question: >                  # one line, appears verbatim on the board
  Does the per-token parity path match FP32 reference logits after the FP16 arena change?
acceptance:                  # machine-checkable checks, see 5.6 for what must NOT go here
  - scripts/gate 61 exits 0
  - examples/block-parity prints PARITY_OK
blocked-by: ["52"]
```

Rules:

- The ticket body is the complete contract. A worker never needs chat history to
  do it. If it does, the ticket is not ready.
- Ticket bodies stay under ~150 lines. Longer contracts split.
- Workers never edit ticket frontmatter and never self-certify. State moves only
  by the transitions in 6.2.

### 5.4 The ledger (`NOTES.md`)

Entry format:

```markdown
## [L212] 2026-11-12T09:25Z arch1: PLE projection done (1188184e)
<prose. measurements with commands and settings, rulings, incidents.>
Supersedes: [L198]
```

Append-only. UTC from `date -u`, never local time relabeled. Entry ids are
monotonic and never reused.

### 5.5 The pinfile (frozen gates)

`gates/pins.toml` maps each gate script to its sha256. A gate is *frozen* when its
hash is in the pinfile. Frozen gates:

- are never edited to change a threshold;
- are verified by hash before every run that will be quoted as a pass;
- read only declared evidence paths and emit pass/fail; they never run the thing
  under test.

A pin may declare `scope` globs — the files the gate watches. Triage (6.7)
uses them to tell an in-scope red from an out-of-scope one; a gate without a
declared scope can never prove a red in-scope.

Changing a gate requires a maintainer decision, a new pin, and a ledger entry.
Quoting a rate or pass from a run of an unpinned or hash-mismatched gate is a
conformance failure.

A pin may be *falsified*: `gate pin <script> --against <defect.patch>` applies
the defect to a throwaway copy of the tree, runs the gate there, and refuses
the pin unless the gate goes red. A defect that will not apply is
`NOT_INJECTED` (a broken anchor is a report, not a pass); a gate that passes
against the defect escaped and must be fixed before it is pinned. Pins
without a demonstration stay valid but the board's census labels them
`unfalsified` — an honesty label, not a failure.

### 5.6 Holdout scenarios

Borrowed directly from StrongDM's scenario testing, adapted for a small fleet.

- A scenario is an end-to-end description of observable behavior, written in prose
  plus a machine-checkable predicate, stored in `scenarios/` **outside the repo
  and outside every path an implementer-role session reads**.
- Implementer tickets may reference a scenario by id. They may not contain its
  predicate. The acceptance block of a ticket may contain regression checks the
  implementer must pass; it may not contain the holdout checks.
- The leak that matters is not the ticket, it is the message. Dispatch prompts,
  ledger entries, and review verdicts cite scenario ids, never predicate text.
  A dispatch that quotes an assertion to the implementer has burned the
  scenario no matter where the file lives.
- Contamination is terminal. A scenario whose predicate has appeared in any
  implementer-visible path is retired and rewritten, not scrubbed. The ledger
  is append-only, so old leaks stay in it; they mark the scenario dead, they
  do not mark the ledger wrong.
- The reviewer and approver read scenarios. A ticket closes only when its holdout
  scenarios pass, run by a role that did not write the code.
- For stochastic or performance behavior, acceptance is **satisfaction**: the
  fraction of sampled runs meeting the predicate, compared against a floor.
  Boolean green from a single sample is not acceptance.

On a single-human box, "outside the read path" is enforced by directory location
plus the dispatch rule that implementer prompts enumerate the files they may read.
It is convention, not sandboxing. State that honestly in the repo's binding rather
than pretending to an isolation you do not have.

### 5.7 The board tool

One command, `codic board`. It regenerates L1 and the Census section of L0 from:
the state directories, the ticket frontmatter, the gate results directory, and
the resource marker. It:

- parses every ticket or fails naming the file;
- enforces the token budgets of 4.2;
- refuses to run if a ticket file sits in an unknown directory;
- writes via tmp+rename.

State writes are concurrency-safe by construction (#103): every rewrite
goes through a uniquely-named temp file and an atomic rename, so a
reader never sees a partial file; every check-then-mutate sequence
(ledger id assignment, advancement journal append, ticket transition,
epoch swap, deadline wake) holds one `flock` on its domain under
`state/locks/`. Same host, same filesystem — no database, no
distributed locking. Window admission stays `O_EXCL`-atomic.

The board also reports liveness (#70): ready work whose `blocked-by` is
empty, free role capacity, and no dispatch within `[watchdog].after_secs`
produce an `idle capacity` block naming the exact blocker per ticket —
resource held (with holder), open ask pending, or "no blocker named".
Nominal lanes quietly run serially when nothing complains. The block is
surfacing, never auto-dispatch: utilization is not a goal the harness may
pursue on its own.

## 6. Protocols

### 6.1 Agent boot and recovery

Every role session, on start and after any compaction or amnesia:

1. Read `STATE.md` in full.
2. Load the role's declared skill set (4.4).
3. Read the L1 rows for the ticket ids it was handed.
4. Expand L2 only for those ids.

Steps 1 and 2 together are the whole orientation. If either is insufficient to
act correctly, that is a defect in L0 or in the skill set, and fixing it is
itself a ticket.

No agent is ever oriented by a summary of prior chat. If L0 is insufficient to
act correctly, that is a defect in L0, and fixing it is itself a ticket.

One ticket per session. A worker slot's boot carries at most one ticket:
`dispatch --send` claims the slot, and reports and verdicts stamp the slot's
boot time. Evidence from a boot that already carries another ticket's evidence
is refused at write time, and check fails it (I16). The rule is per ticket, not
per message: deltas on the same ticket reuse the session. The orchestrator
relaunches between tickets — `dispatch --send --fresh` stops, relaunches, and
sends in one step. The orchestrator itself is exempt; it is stateless by R3,
not by boot stamp. Slots launched outside the harness carry no stamp and no
guarantee.

Per-role slot counts are a hard cap, not an aspiration: `[agents.<role>].count`
bounds the roster, `codic launch` refuses beyond it, and check fails an
over-cap roster (I17). Wanting more parallelism is a config change the
maintainer makes, never a launch the orchestrator takes.

### 6.2 Ticket lifecycle

```
ready -> doing        orchestrator admits; worktree exists; gate label warm
doing -> review       implementer files evidence, never moves the file itself;
                      reviewer or orchestrator moves it after evidence lands
review -> reviewed    reviewer's written verdict (accept or reject + findings)
reviewed -> held|done approver moves; held only if the ticket declares resource:
held -> done          evidence passes the frozen gate or the ticket's acceptance
any -> blocked        with a ledger entry naming what unblocks it
done -> (archived)    law and ledger keep the residue; the tree stays small
```

Rejection keeps a ticket out of any exclusive-resource window. A reviewer
rejection is terminal for that attempt: back to `doing` with the findings, not to
a window.

`blocked-by` entries are ticket ids or `resource:<name>`, so "the GPU is held by
a maintainer experiment" is representable state rather than an informal pause;
the Census names the current holder of each declared resource (4.2).

### 6.3 Supersede protocol

When any ruling, policy, or documented fact changes:

1. Append the new entry to the ledger, citing `Supersedes: [Lxxx]`.
2. Edit the affected Law line in `STATE.md` in place, citing the new entry.
3. If the change touches a frozen gate or this spec, require maintainer.

Nothing is deleted from the ledger. Nothing stale survives in Law.

### 6.4 Exclusive-resource windows

Generalized from the reference fleet's GPU window. Wherever the repo declares a
scarce exclusive resource (GPU, staging environment, paid API quota, license seat):

- One marker directory means the window is open. Admission is marker presence and
  the live state of the resource. Never a heuristic like free memory.
- Only one tool creates the marker. Everything else refuses while it exists.
- The window tool builds and syncs everything it can *before* taking the marker,
  while the resource still serves everyone else.
- A watchdog restores the resource on caller death and leaves a `force-restored`
  marker that the caller must check before quoting any number taken after it.
- A step that ran and returned nonzero is a result, not a lost window. Lost-device
  and negative-result get different exit codes and different log lines. Conflating
  them is how a correct negative result gets retried into the ground.
- Workers never touch the resource. They file a request; the orchestrator admits
  work to the resource through a window (6.11).

### 6.5 Wake and addressing

- Long jobs run detached from every agent session (setsid, systemd, container).
  No agent session is a job supervisor.
- Wake registration happens before launch. The launcher records the wake target
  by name and refuses to start the job if the name does not resolve through the
  harness. `codic check` verifies every roster name resolves and every running
  detached job has a registration (I10). A job whose wake target cannot be
  named is a job nobody will hear from, which is the lost-wakeup incident in
  advance.
- On completion the job wakes the responsible role **by name** (R2). The wake
  message states what finished and where the evidence is, in one line.
- A wake is a nudge, not a state store. The job also writes its result to a
  file the agent reads on boot, so a dropped wake delays orientation instead
  of destroying it.
- Job records carry identity (`--ticket`) and an optional deadline
  (`--deadline SECS`). `codic jobs` lists running and finished jobs with
  exit, age, wake target, and ticket, so a fresh epoch reconciles the
  machine's work without the previous conversation. A running job past its
  deadline wakes its watcher once, with the log tail: a stalled job is
  attributable, not merely late.
- Delivery is not acknowledgment (#106). The completion marker records
  that the notification landed; the durable result file stays the
  authority. A finished job without `codic jobs --ack <job>` surfaces at
  `status` and in every successor's boot manifest, so a wake consumed by
  an agent that was replaced before acting still reaches whoever boots
  next. Ack is cooperative bookkeeping, not a messaging subsystem.
- An agent that must wait for a detached job ends its turn. Waiting in-session is
  forbidden; it burns context and dies with the session.
- A block is a report, not a paragraph. An agent that types its block into chat
  notifies no one: chat output is not a signal, and the slot looks busy until a
  watchdog fires. `codic sweep` is the triage between signals: for every claimed
  ticket it says whether a report has landed since the claim, and tails the pane
  of every silent slot so the orchestrator reads what the worker is saying
  instead of tab-hopping.

### 6.6 Budget the writes

Blocked loops are bounded too — I19's sibling, the hop cap Munder Difflin
converged on from the messaging side. `codic report blocked` counts rounds on
the ticket (`blocks:`, machine-managed); a rework that changes the contract
(question + acceptance + files) restarts the count, a `done` report clears it.
A second block at a byte-identical contract raises an ask (6.8) and
`codic dispatch` refuses the ticket: a fresh session would pay full price to
hit the same wall. The human's answer releases the gate; so does reworking the
contract.

The largest live context sink is not the state files, it is what agents write to
each other. One implementer session compacted at 207K tokens on 2026-11-12, and
the dispatches feeding it were re-pasted briefs.

- A dispatch is: ticket id, the delta since the last dispatch, and the budget
  declaration (which model, which slots it may spend). The ticket is the
  contract (5.3); re-pasting it into the prompt creates a second, drifting copy
  of the contract and is forbidden.
- The handoff boots the recipient: the skill path resolves from the recipient
  slot's roster role when the slot is known, and the header names the ticket's
  role separately when they differ. A cross-role dispatch (an architect
  hardening an implementer ticket) must not silently mis-boot the worker; the
  dispatched model stamp follows the recipient slot for the same reason.
- Wake messages are one line (6.5). Verdicts land in evidence files, not in the
  prompt that announces them.
- Dispatch templates are generated from ticket frontmatter and capped in size
  (I11). A template that embeds a ticket body or a scenario predicate fails the
  check.
- `dispatch --send <slot>` claims the ticket for that slot at the next epoch
  (`state/claims/<id>.claim`). A `report` from any other slot is refused: a
  zombie worker whose ticket was re-dispatched cannot land a late report on
  the new owner's work. Re-dispatch re-claims; moving the ticket ends the
  claim. A working ticket claimed by a slot that no longer resolves is
  stranded, and check says so (I10).
- Every dispatch records its exact bytes in `evidence/<id>/dispatches.log`
  (timestamp, slot or `file`, sha256): "what was this agent told" is evidence,
  not memory.
- `codic trail <id> "<decision>" [--replaces <row>]` appends to
  `evidence/<id>/trail.tsv` — the per-ticket *why*: choice, supersede
  pointer, timestamp. `codic trail <id>` prints the live chain (superseded
  rows stay in the file, out of the print). No check rule: an artifact, not
  a gate. The reviewer reads the trail before the diff.
- A dispatch never rewrites a ticket that a verdict has pinned (I14): the
  model stamp is skipped, the handoff says `render_skipped: verdict pinned at
  <sha>`, and the only way to restamp is a re-review. The pin is the security
  property of the review chain; a convenience stamp never outranks it.
- `dispatch --send` refuses a slot whose current boot already reported another
  ticket (`boot already reported <id>; relaunch or use --fresh`): the refusal
  belongs at dispatch time, not after the second job is finished and only the
  stamp is refused (6.1, I16).
- A slot holding a live claim for a different ticket refuses a new dispatch:
  one ticket per session (6.1). `--fresh` overrides by stopping and relaunching
  the slot first, releasing its old claim for re-dispatch.

### 6.7 Merge queue

Parallel implementers land on one main. Two merges racing is how the second
inherits the first's breakage, so landing is serialized.

- The queue is tickets in `reviewed` that declare `worktree:`, ordered by
  ticket id.
- `codic merge next` walks the queue in id order and lands the first
  mergeable ticket: it takes `state/merge.lock` (holder pid
  and ticket inside; a lock whose pid is dead is stale and is replaced with a
  warning), resolves the worktree's branch, merges it into the current branch
  with `--no-ff`, and appends a ledger line naming ticket, branch, and result
  commit. A ticket whose branch is already merged is awaiting close-out, not
  a merge: it is skipped with a line, never a stall — merge throughput must
  not depend on close-out latency.
- On conflict the merge is aborted, the lock released, and the command exits
  with a diagnostic: resolution happens in the worktree, then `next` runs
  again. If HEAD moved anyway — an anomaly, not a conflict — the repo is
  rewound to the pre-merge commit recorded in the lock before exiting.
- Landing refuses a dirty index: staged changes that disagree with HEAD are
  the silent-revert incident class — the next `git add -A && git commit`
  commits a revert of landed work with no error anywhere — so `next` exits
  before touching the lock and names the repair (`git reset`).
- Landing re-reads the ticket from disk: a ticket that left `reviewed`
  between the queue snapshot and the landing step is skipped with a line and
  the walk continues. A green snapshot is not a green landing.
- Git is the truth: if a previous merge landed but died before its ledger
  line, `next` detects the already-merged branch and appends the missing
  ledger line marked `(reconciled)` instead of silently skipping the audit
  trail. An interrupted merge is not a failed one.
- Merging does not move the ticket. Only the approver moves tickets to `done`
  (R1).
- `codic merge status` shows the queue and the lock.
- Gate reds are triaged, not blamed (Archon's CI-at-head doctrine):
  `codic gate triage <name>` runs the frozen gate at head. A red whose
  gate scope (declared at pin time, `--scope <glob>`) intersects the head
  ticket's `files:` is `bounce(scope)` — the ticket returns to review. An
  out-of-scope red gets exactly one rerun at the same head; if it clears
  the queue continues, if it repeats it escalates as an ask (6.8): a red
  nobody's diff explains is the fleet's problem, not the author's. The
  ledger kinds `bounce(scope)` and `bounce(flaky, rerun-N)` make
  flakiness greppable per gate.

### 6.8 The decision queue

The scarce resource is human decisions, so they get a queue, not scrollback.
`codic ask <ticket> "<question>" [--option a --option b --recommend a]`
writes `state/asks/<ts>-<ticket>.md` (open, with topic, options,
recommendation) and wakes the configured watcher the way a report does.
`codic answer <ask> "<decision>"` marks it answered, appends a ledger line
citing the ask file (and says so when the answer overrode the
recommendation), and wakes the asking slot. The board renders open asks under
*decisions pending*; one older than the watchdog interval is marked stale.
`codic asks --since <ts>` counts asks per topic and how often the
recommendation was overridden: a class recurring three times is a Law
candidate — decide it once, write the line (4.3). An ask is the orchestrator
handing the decision *to* the human; answering it is never the
orchestrator's move.

### 6.9 Bounded orchestration epochs

A persistent role must not require a persistent conversation. The orchestrator
is the long-lived session par excellence: rosters show it running for days
while workers rotate per ticket, and a degraded session reasons from its
conversation instead of from the state Codicil externalized. Epochs bound
that lifetime mechanically — rotation never asks the session whether it
feels degraded, because a corrupted context cannot judge its own corruption.

`[epoch]` config (off by default; enable per fleet and measure): managed
`roles`, `max_age_secs`, `max_wakes`, and `mode`. Every wake delivered to a
managed slot passes one chokepoint that checks the epoch: session age, wakes
delivered, and drift between the Law revision at boot and the current Law
hash (the ledger head rides along in receipts but is too chatty to trigger).
On expiry, `directive` mode prefixes the wake with a mandatory
`codic epoch rotate` command; `rotate` mode swaps the session at the wake
boundary: a handoff checkpoint (pointers to board, ledger, claims, asks,
outstanding jobs — never copies) lands in `state/epoch/`, the slot is
stopped and relaunched, and the fresh epoch is booted with a compact manifest
(current Law, board, running jobs, open asks) followed by the original wake,
so no signal is lost. If the swap fails, the wake still lands: a degraded
orchestrator beats none, and the expiry is reported.

`codic epoch status` prints each managed slot's age, wakes, boot revision
versus current, and verdict; `codic epoch rotate [slot]` forces a rotation
from any shell — the swap runs detached because it may stop the very pane
that requested it. The handoff is state: a fresh epoch recovers assignments,
jobs, and pending asks from disk, not from a human-written handoff prompt.

A retired epoch must also be unable to *act*. Every launch writes a boot
receipt (`state/runs/boot-<slot>-<stamp>.md`): the epoch identity and the
Law/ledger revisions the session was presented — auditable after the fact.
Consequential mutations (`dispatch`, `merge next`, `answer`, `ticket
new/move`, `verdict`) accept `--as <slot>` and are fenced: if that slot's
epoch is expired — age, wakes, superseded Law, or a named successor — the
mutation is refused with the way back (re-read the files, or rotate). The
split-brain guard is explicit: one epoch per role holds authority, so a
second launch marks the first `superseded_by` and the old slot's mutations
fail by name, never silently. A directive the session can ignore is a
suggestion; a mutation it cannot perform is a Law.

Expiry is evaluated at every wake boundary *and* at every command a slot
names itself in (`--as`, including `board --as`): a session that receives
no wakes is caught on its own next action rather than staying authorized
on stale context indefinitely. Consequential mutations validate freshness
before the mutation, never after. Detached jobs survive session
replacement: their durable records outlive any epoch, and the successor
reconciles them from `codic jobs`. Fencing covers the canonical mutation
boundaries; actions the fleet takes outside Codicil (raw shell, direct
git) are beyond any fence — the epoch makes staleness costly where it
matters, not impossible elsewhere. An idle expired slot does no
consequential work, so it is safe unrotated; a timer that rotates idle
sessions is deferred until a concrete deficiency demands one.

### 6.10 Objectives

The board shows what is happening; objectives say what it is for. STATE.md
carries a project-authored `## Objectives` section — objective, current
measured outcome, gap, next evidence-producing candidate, a few lines each.
Codicil stores the section, renders its bullets atop the board and into
every epoch boot manifest, and never hardcodes metrics: the shared failure
of long fleets is drifting onto the visible proxy — infrastructure churn
while the measured goal stalls, the newest ticket becoming the de facto
objective — and only the project knows its number. The orchestrator skill
requires every dispatch to name the objective it advances; work that only
unblocks other work says so. An empty block is rendered as empty on
purpose: an unstated objective is a finding, not a default.

The board renders **objective coverage** (#87): for each objective, the
tickets pointing at it, as active / ready / blocked / none. Coverage is
explicitly not advancement — a line of active tickets says work aims
here, never that the objective moved. Advancement is a separate,
evidence-bound claim (6.15); the board's disclaimer is the difference
between a scoreboard and a receipt.

### 6.11 Window admission

Admission to an exclusive resource (a device window) is a command, not a
hand-written marker. `codic window open <res> --ticket <id> --as <slot>`
does three things in one step: it fences the slot (a retired epoch has no
admission authority, 6.9); it verifies the ticket declares that resource
and sits in flight (`doing`/`held`); and it runs the governance check *at
the admission moment* — a check performed "earlier, probably still true"
is the check-to-use race that admitted a window into renewed pin failures.
The marker binds holder, ticket, contract sha, and the Law/ledger
revisions: the exact state the admission was granted against. `codic
window close` removes it. I21 keeps the binding honest: a bound marker
whose ticket's contract changed mid-window fails — the device is running
work nobody admitted — and Law drift since open warns. Legacy free-text
markers warn until migrated. Admission is never granted to satisfy
utilization; it is granted to a contract.

### 6.12 Harness integrity

The fleet does not edit its own governance. The install tree is a git
clone, so the clone is its own integrity manifest: tracked files at HEAD
are the expected identity, and I22 fails when `lib/`, `bin/`, or
`templates/` drift from it. The boundary is **detection, not prevention**
- the fleet keeps filesystem write; what drift costs is authority. While
the tree drifts, consequential operations - dispatch, verdict, merge,
window admission, ticket creation, done/held moves - are refused, because
each grants new authority or releases a constraint. Finalization is never
refused: report, answer, ask, window close, and epoch rotate stay
available, so an integrity failure mid-flight strands neither work nor a
held device. Improvements to Codicil have one path: file the change
upstream; the maintainer merges. `codic harness audit` is the
maintainer-side check: it compares the install against the live upstream,
which the fleet's own clone cannot rewrite.

Three levels, honestly separated (#105). **Accidental modification** —
tree-vs-HEAD drift — is detected by I22. **Tampering that commits into
the local clone** clears tree-vs-HEAD drift; the maintainer-approved
anchor revision (`state/gates/harness.toml`, `rev = "<sha>"`) closes
that by pinning the expected HEAD, so moving HEAD is itself reported as
drift. **Independently protected identity** is the upstream remote:
`harness audit --remote` is the only comparison the fleet cannot
influence. All three are detection; none prevents a write. Git
inspection failures are fail-closed: unverifiable identity is drift,
never a clean tree. Filesystem immutability (chattr, read-only mounts)
is opportunistic hardening where the host supports it; it is not the
mechanism.

### 6.13 Burn budgets

Sessions are the fleet's scarcest resource, and the demonstrated failure
is paying for the same investigation twice: a ticket stalls, a successor
ticket (or a reworded contract) starts the same work on a fresh counter.
Burn is therefore inherited. Every dispatch increments the ticket's
`burn`; the budget is computed over the **package** — the transitive
closure of `parent:` edges — so siblings share it and a successor starts
already in the lineage's debt. `blocked-by` does not inherit: dependency
is not lineage. Contract changes, new tickets, and raised asks never
refill the meter; only an answered burn-budget ask does, as a recorded
grant that raises the ceiling without erasing the history. Exhaustion
freezes dispatch **within the package** and raises one ask at the root;
unrelated packages keep running. The check and the increment share one
lock, so concurrent dispatches cannot collectively overcommit. Parent
edges must resolve and stay acyclic (I23) — the rollup walks them.

Membership is exact: a ticket belongs only to the root reached by its
parent chain. Dispatch admission, delivery and charging share the same
lock. A refusal before delivery does not increment either the evidence
log or the display counter. A successful file dispatch charges after its
artifact is written; a successful `--send` charges after wake delivery,
even if a later claim, model stamp or watchdog operation fails. Historical
records and existing grants are not changed by the hotfix.

### 6.14 Role authorization

Fencing answers who is acting; authorization answers what that identity
may do. `[authz]` in codic.toml maps each role to the canonical mutation
boundaries it may cross: `dispatch`, `merge`, `verdict`, `ticket`,
`window`, `ask`, `answer`, `run`, `report`. An empty list grants all; a
role absent from the table is unrestricted. The defaults reproduce the
pre-#85 behavior exactly, so enabling authorization is a config change,
not a migration. The table is generic: no Principal Architect, no
mandatory approval hierarchy, no organizational structure is hardcoded —
projects define roles and grant them authorities. A refusal names the
missing authority and the grant list, at the same boundary the fence
uses: the refusal is the mechanism.

The boundary this draws is cooperative, not authentication: inside one
trust domain (same user, same filesystem) it stops a misconfigured or
confused agent; it does not and cannot stop a hostile process with
shell or filesystem access — OS isolation is the layer for that, and
Codicil never claims otherwise. Two known pass-throughs in default mode
are deliberate: commands with no `--as` (maintainer operation) and
roles absent from the table (backward compatibility). `strict = true`
closes the first for consequential mutations — the slot must be a
roster-recognized identity whose role is explicitly listed — while
`CODIC_MAINTAINER=1` keeps legitimate maintainer operation working.
Strict mode is opt-in; default mode is unchanged.

### 6.15 Advancement evidence

Landed tickets are not progress: a fleet can land dozens of tickets
without moving an objective. Codicil does not judge what advancement
means — the project does — but it refuses to let an objective go quiet
without anyone noticing. An advancement event is an accept verdict that
names the objective it advances (`codic verdict --advance N`); the
verdict is the event's provenance, so an agent's unsupported declaration
is not evidence and cannot reset the clock. The event id is the hash of
the evidence tuple — ticket, accepted commit, objective — so replaying
identical evidence is a no-op no matter how the ticket's mutable review
metadata moved, while each distinct accepted revision stays a distinct
event. `check` (I24) verifies the backing verdict exists, carries the
claimed commit, and is an ACCEPT — a reject verdict or forged event
warns and does not count. When an objective has no valid event within
the configured window, one scoped ask is raised for that objective
alone. Codicil
detects absence; interpretation stays with the project. Freshness is
precise: an event counts while its elapsed age is within the window
(whole and fractional alike), a malformed or far-future stamp is
invalid evidence that warns instead of resetting the clock, and the
escalation stays scoped to the one objective — never a global freeze.

### 6.16 Law enforcement audit

Law is only as strong as what refuses you. `codic law audit` reads
`state/gates/laws.toml`, where every Law line is classified:
`mechanical` (a check rule refuses), `review` (binding through
independent review — the verdict ladder, reject caps), `maintainer`
(reserved to the human), `advisory` (guidance), or `none`. The audit
reports unmapped lines, stale citations (a mechanical line whose rule
no longer exists — the Law is enforced by nothing), and orphan mappings.
Nothing is auto-demoted: judgment-dependent obligations stay binding via
the review class. The mapping lives beside the gates, not in Law, so the
I1 token budget stays on the rules themselves.

## 7. Invariants

Machine-checkable. `codic check` (8) enforces all of them.

- I1  Law ≤ 2,048 tokens; Census ≤ 1,024; L1 ≤ 8,192.
- I2  Every Law line cites a ledger id that exists.
- I3  Ledger is append-only: the tool verifies the file's prefix hash chain
      against the last recorded checkpoint before regenerating anything.
- I4  Every ticket parses; every ticket sits in a known state directory; every
      frontmatter field is in schema. Ticket ids are permanent addresses: one
      id may not appear twice across the live states and `archive/`, because
      `evidence/<id>/` is shared by everything bearing the id. `blocked-by`
      ticket-id targets must exist (live or archived) and the graph must be
      acyclic; a cycle is a deadlock no dispatch clears, and a missing target
      never unblocks. `resource:<name>` targets are exempt (the Census names
      window holders).
- I5  Every frozen gate matches its pin.
- I6  No script or dispatch template addresses an agent by pane id or pid.
- I7  Every `done` ticket has a reviewer verdict and, any declared `resource:`, a
      window evidence directory (6.11).
- I8  No implementer-visible path contains a holdout predicate: ticket read
      paths, the ledger, and the dispatch templates are all grepped against
      `scenarios/`. The ledger check applies to entries appended after a
      scenario's designation date; earlier leaks retire the scenario (5.6).
- I9  Census counts equal directory counts.
- I10 Every roster name resolves through the harness, every running
      detached job and armed watchdog has a wake registration whose target
      resolves, and no working ticket (`doing`, `held`) is claimed by a slot
      that does not resolve — a stranded claim is work held by a ghost, and
      check names the epoch so the re-dispatch decision is explicit.
- I11 Dispatch templates are generated from ticket frontmatter, within budget,
      and contain no scenario predicates.
- I12 Every role has a declared skill set within budget, and every law line
      carries a citation, an owner tag, and a counterexample clause.
- I13 Two in-flight tickets (`doing` or `review`) must not have intersecting
      `files:` write scopes. Matching is glob-aware and conservative: a
      pattern collides with any path or pattern it can match, and two
      patterns sharing a literal directory prefix collide — a false collision
      costs a re-scope, a missed one costs a merge war. A ticket may defer
      paths it deliberately leaves to another ticket
      (`deferred_files:`); deferred paths are not in-flight. The deferral is a
      promise with paperwork: each entry carries `(since <date>: <unblock
      condition>)`, and a path listed in both `files` and `deferred_files` is
      a contradiction. Both warn. Two working tickets (`doing` or `held`) must
      not declare the same `resource:` — an exclusive window takes one writer.
      And a working ticket must not scope onto the fleet's own exam: gates or
      scenarios under `files:` fail — a builder that can edit its own defect
      set can pass it; those paths change only via maintainer PRs.
- I14 Every `done` ticket's verdict records the exact commit it reviewed
      (`commit: <sha>`), and that commit exists in the fleet repository or the
      codic install tree (harness tickets commit to the clone). A verdict
      on a stale commit is a verdict on code that never shipped. The verdict
      also pins the contract it answered (`ticket-sha: <sha256 of the ticket
      file>`, written by `codic verdict`): a ticket edited after review
      invalidates the verdict that answered it. A verdict without the
      contract pin warns until re-reviewed through the command. Sha sources
      are the fleet repo, the install tree, and the explicitly named
      `[check] satellite_roots` (relative paths under the install tree —
      never a directory scan, so a planted repo cannot legitimize a
      fabricated pin). A verdict may grade itself on the evidence ladder
      (`evidence: said|pointed|walked|ran|reproduced` — how far the review
      walked); an accept graded below `walked` warns: the diff was never read.
- I15 When `[review] cross_family` is enabled, the verdict's `model:` family
      must differ from the ticket's dispatched `model:` family. Fleets with
      access to one model family opt out and keep same-family review from a
      fresh session; the verdict still names its model.
- I16 No slot boot carries evidence for two tickets. Reports and verdicts
      stamped with the slot's boot time make a stale-context worker
      mechanically visible: the second ticket's evidence is refused at write
      time, and a boot that carries two tickets' evidence fails the check.
      Evidence without a stamp (written before the rule, or by a slot launched
      outside the harness) cannot be judged and passes.
- I17 The roster holds no more slots for a role than `[agents.<role>].count`
      allows. The cap is the maintainer's config, not the orchestrator's
      judgment about parallelism: `codic launch` refuses at the cap (a human
      may `--force` once), and an over-cap roster fails the check either way.
- I18 The managed codic block in `AGENTS.md`/`CLAUDE.md` matches the install
      tree's template. A harness update (`git -C .codic pull`) that leaves
      stale boot guidance in the repo warns — the block is guidance the human
      may be editing, so it never fails, but boot rules must match the
      harness that booted with them.
- I19 Reject loops are bounded. `codic verdict reject` counts rounds on the
      ticket (`attempts:`, reset by an accept) and pins the acceptance text it
      rejected. Two rounds warn — the third must change the contract. A
      ticket re-rejected with byte-identical acceptance lines
      fails: the loop is spinning on the same misunderstanding, and only a
      changed contract (question, acceptance, or scope) can end it.
- I20 Every ask in `state/asks/` references a ticket that exists. A decision
      queued against a nonexistent ticket is a decision nobody can act on;
      it fails check rather than aging quietly on the board.
- I21 A resource window marker is a bound admission (6.11): a bound marker
      whose ticket's contract changed after admission fails — the device is
      running work nobody admitted; Law drift since open warns, and a
      legacy free-text marker warns until migrated to `codic window open`.
- I22 The install tree matches its pinned harness commit (6.12): drift in
      `lib/`, `bin/`, or `templates/` fails — the code enforcing the rules
      is not the code that was shipped — and consequential operations are
      refused until the tree is restored or the change lands upstream.
- I23 Every `parent:` reference resolves to a ticket in a state directory
      and the parent chain is acyclic — the lineage budget is computed by
      walking it, so a dangling or looping edge makes the freeze unresolvable
      (6.13).
- I24 Every objective has a verdict-backed advancement event within the
      project's window (6.15); absence warns and raises one scoped ask.
      Events without a real verdict behind them are not evidence.

## 8. `codic check`

One command, run by CI and by `codic board` before publishing L0.
It enforces I1 through I20 and exits nonzero on any violation. This is the
Atelier lesson generalized: the seam between "what the generator assumes" and
"what the files actually look like" is where fleets die, so make the seam a
command. A schema mismatch that surfaces after a 25-minute exclusive-resource
blackout costs the scarcest thing the fleet has; the same mismatch caught by
`codic check` costs nothing.

Guard minimalism applies to invariants: a check is added when a violation is
mechanically detectable AND has happened or is cheap to exploit; an invariant
that merely restates something another check already establishes is a
sentence in the invariant it depends on, not a new check. Every check is a
future false positive with a name — propose the smallest one that would have
caught the incident.

## 9. Portability

The pattern is repo-agnostic by construction. What follows is the honest split.

### 9.1 Generic core (transfers unchanged)

The pyramid and its budgets (4.2), law/ledger separation and supersede protocol
(4.3, 6.3), ticket-as-complete-contract with directory-as-state (5.3, 6.2), role
separation and the no-self-acceptance rule (4.1), frozen gates with a pinfile
(5.5), holdout scenarios and satisfaction acceptance (5.6), boot-from-disk
recovery (6.1), named agents and detached jobs (6.5), and the conformance checker
(8). None of this mentions GPUs, Rust, or any particular project.

### 9.2 Per-repo bindings (each repo supplies these)

| binding | reference fleet | a webapp's plausible value |
| --- | --- | --- |
| exclusive resource + window tool | the GPU, a window tool | staging env, or none |
| frozen gates + pins | `bench-gate.sh` | e2e suite, load test |
| role-to-model mapping | the agent CLI's own config | provider config in codic.toml |
| harness addressing | Herdr pane names | tmux, k8s jobs |
| scenario store | a path outside the repo | any non-repo path |
| ledger/board location | a queue dir outside the repo | `.codic/state/` in repo |
| role skill sets | per-role skill files, declared and budgeted | `state/skills/<role>.md` |
| external strategy approver | an out-of-band second opinion that survives blackouts (observation is never a grant) | optional; only where a scarce resource makes ordering decisions worth a second opinion |

### 9.3 Porting checklist

1. Create the state directories and move state out of the tracked tree if the repo
   treats run records as noise.
2. Install codic (`git clone … .codic && .codic/bin/codic init`). Budgets and
   invariants are not configurable per repo; that is the point.
3. Pin the gates you already trust. Everything unpinned is provisional until pinned.
4. Write the first Law file by hand, once, from the current rulings only. Cite
   whatever history exists even if ids are retroactive. Give every line its
   counterexample clause.
5. Declare each role's skill set in one budgeted file and put it in the boot
   sequence. Harvest the lessons your sessions currently re-derive.
6. Name every agent pane/session. Fix every script that addresses by id.
7. Move acceptance predicates the implementer must not see into `scenarios/`.
   Start with the two or three that actually gate releases.
8. Run `codic check` in CI. A fleet that cannot pass its own checker is not
   running this pattern, it is running vibes.

### 9.4 Known limits of the pattern

- Single-human boxes: holdout isolation is convention, not enforcement (5.6).
- Sub-second feedback loops need no windows at all; skip 6.4 entirely rather than
  building ceremony for a laptop.
- The pattern does not make a bad ticket contract executable. It makes an
  incomplete contract visible at admission instead of at hour nine.
- Budgets force compression, and compression can drop a load-bearing nuance.
  Expansion-by-citation only helps an agent that knows what it is missing, and
  the whole failure is that it does not. The mitigation is therefore not the
  citation but the counterexample clause (4.2): law carries the shape of its
  own misreading, and a ruling too big for that moves to a skill or a gate. A
  budget that forces law to be complete-or-promoted is the point; a budget
  that only forces it to be short is a shorter way to fail.

## Annex B. Lineage of each mechanism

| mechanism | origin |
| --- | --- |
| Pyramid Summaries, zoom levels | StrongDM Techniques page, adapted from pyramid TIFF / map tiles |
| scenarios as holdout, satisfaction | StrongDM, citing Cem Kaner's scenario testing (2003) |
| filesystem as memory, directories as state | StrongDM "The Filesystem" technique; already the reference fleet's practice |
| machine-checkable seam as a command | Atelier's `check:contract`, generalized |
| detached job + named wake | the reference fleet's window postmortems, 2026-11-11/12 |
| admission by marker presence, never memory floor | the reference fleet's hard-kill incident (350 MiB margin against an 89 GB pinned engine) |
| result vs lost-device separation | windows that retried correct negative results |
| boot-from-disk recovery | a retired harness's runbook: "recovery is never memory" |
| skill layer bound to roles, not sessions | the reference fleet's orchestrator review of draft 1; existing per-role skills practice |
| counterexample clause in law | the delegation rule that needed it: the named trap is what makes the rule load-bearing |
| wake registration before launch | the reference fleet's lost-wakeup incident, 2026-11-12 |
| dispatch = ticket id + delta | the reference fleet's 207K-token compaction, orchestrator report 2026-11-12 |
| contamination retires the scenario | standard holdout hygiene, applied after a dispatch leaked a predicate |
