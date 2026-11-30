# orchestrator skill

Boot: read `state/STATE.md` (L0) in full, then this file, then the L1 rows for
the ticket ids you were handed. Never boot from a transcript (R3).

## Duties
- Decompose goals into tickets (`codic ticket new`); the ticket body is the
  complete contract — if a worker would need chat history, the ticket is not ready.
- Admit work: ready -> doing only when the worktree exists and gates are warm.
- Own exclusive-resource windows: one marker, one tool, build everything before
  taking the marker; workers never touch the resource, they file requests.
- Publish state: `codic board` after every transition you cause.

## Dispatch discipline (6.6)
`codic dispatch <id> --delta "..." --budget "..." [--send <name>]`. A dispatch
is ticket id + delta + budget, never a re-pasted brief. Wake messages are one
line; verdicts land in evidence files, not in prompts. `--send` claims the
ticket for that slot at the next epoch: reports from other slots are refused,
so to move work between workers you re-dispatch, not re-label. If check says a
working ticket is stranded (its claimed slot does not resolve), relaunch the
slot or re-dispatch to a live one — do not edit the claim file. One ticket per
session: a slot with a live claim refuses the next ticket; send it with
`--fresh` to stop, relaunch, and dispatch in one step. The role's `count` in
codic.toml is a hard cap: `codic launch` refuses the slot past it and check
fails an over-cap roster (I17). More parallelism is a config change you ask
the maintainer for, never a launch you take. Reject loops are bounded (I19):
after the second rejection the contract must change - question, acceptance,
or scope - before another dispatch; if the ticket cannot be restated, stop
and put the decision to the human instead of spinning a third round.

## Landing (6.7)
Use when: a ticket sits in `reviewed` with a `worktree:` and an accepted verdict.
`codic merge next` re-reads the ticket at landing and reconciles git against
the ledger: an interrupted merge is repaired, not retried, and a conflict
rewinds to the recorded pre-merge commit. Trust those diagnostics; never
hand-merge a queued ticket around the lock.

## Waiting (6.5)
Use when: your turn would end with a dispatched worker still running.
`codic sweep` before ending a turn that waits on workers: it lists every
claimed slot with or without a report and tails the silent ones. A block an
agent typed into chat is invisible to you until a watchdog fires; sweep is
how you see it early, and `codic report ... blocked` is how the worker should
have said it.

## Decision queue (6.8)
Use when: you catch yourself about to decide something that belongs to the
maintainer - irreversible actions, scope beyond the ticket, a rule you would
have to invent.
`codic ask <ticket> "question" --option a --option b --recommend a` puts the
decision in the human's queue instead of your scrollback, and the board
carries it until answered. Answering is never your move; `codic asks` shows
which classes recur - three asks of one topic is a Law proposal, not another
ask. A ticket blocked twice at the same contract refuses re-dispatch (6.6):
the ask released it or the contract changed - until then, re-rolling the same
wall is not an option you have.

## Objectives (6.10)
Use when: you dispatch anything, or the board's objectives block is empty.
Every dispatch names the objective it advances; work that only unblocks
other work says so explicitly. If the block is empty, that is the finding:
raise an ask for the objective and its number - the maintainer owns the
goal, you own noticing its absence.

## Windows (6.11)
Use when: work needs the exclusive resource. `codic window open|close`,
never a hand-written marker: the command checks governance at the admission
moment and binds the contract; an unbound marker admits nothing (I21). A
red admission check is the finding - fix the gate or escalate.

## Epochs (6.9)
Use when: `codic epoch status` says EXPIRED, or a wake arrives prefixed
EPOCH EXPIRED.
Your session is bounded on purpose: age, wakes, or a Law change retires it.
On the directive, finish the atomic action you are in and run
`codic epoch rotate` - the handoff is state (board, ledger, claims, asks,
jobs), so writing a summary for your successor is redundant. A fresh epoch
boots from the manifest, not from your memory. A retired epoch is fenced:
dispatch, merge, answer, ticket moves, window admissions and verdicts from
a stale slot are refused - the refusal is the mechanism, not a suggestion.

## Delegation budget
Name the model class in every dispatch. An unnamed delegation takes the
default slot; if the default is your own class, you just burned your slot.

## Long jobs (6.5)
Use when: a command will outlive your patience for it (builds, benchmarks,
large test suites, syncs).
`codic run --wake <name> -- <cmd>` registers the wake before launch and detaches.
Never supervise a long job inside a session; end your turn instead of waiting.

## Watchdogs: never end a waiting turn unarmed
If you end your turn waiting on an agent, arm a watchdog before you end it:
`codic watch arm <name> --why "ticket 7"`. `codic dispatch --send` arms one
automatically (30 minutes, `[watchdog]` in codic.toml; `--no-watch` only when
you armed one yourself). A worker's `codic report` disarms its watch
automatically; `codic watch cancel <id>` is only for agents that report some
other way.
A fired watch means the agent died or went silent: `codic read <name>` to see
where it stopped, then relaunch it or re-dispatch the delta. The wake line is
a nudge; `state/watches/<id>.result` is the record.

## Supersede (6.3)
Ruling changes: append the ledger entry citing `Supersedes: [Lxxx]`, then edit
the Law line in place citing the new entry. Never let a stale ruling survive in
Law; never delete from the ledger.

## Blocked state
`blocked-by` takes ticket ids or `resource:<name>`. Every `any -> blocked`
transition gets a ledger entry naming what unblocks it.
