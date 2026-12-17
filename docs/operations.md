# Operating Codicil

Run these commands from the managed Git repository. If your state lives elsewhere, put `--codic /path/to/state-root` before the subcommand. Use `codic --help` for the full command list and `codic <command> --help` for arguments.

Codicil ships two command surfaces. `codic` carries the Core durable-record
verbs (claim, submit, verdict, fact, knowledge, ...) and, for operators and
agents, also composes the Fleet verbs so one binary does everything.
`codic-fleet` carries only the Fleet execution verbs (run, worker, launch,
status, doctor, reconcile, ...). Day-to-day you use `codic`; the runner drives
itself through `codic-fleet`.

## See what's happening

| Command | What it tells you |
|---|---|
| `codic status` | Ticket counts and whether the runner is admitting new work |
| `codic board` | The ticket board |
| `codic ticket show T1` | One ticket's contract and current state |
| `codic agents` | Active agents and the tickets they're working on |
| `codic watch <name>` | Live output from one agent |
| `codic blockers` | Work that needs a human decision |
| `codic doctor` | A recovery report across tickets, sessions, and resources |
| `codic events` | The event journal in sequence order |

## When a ticket needs help

Start with `codic blockers` and `codic ticket show <id>`. A missing submission means the agent didn't complete the submission protocol; it's different from a reviewer rejecting the implementation. If review or integration fails, read the recorded evidence before requeueing the ticket. An integration conflict can leave the implementation approved while Codicil asks for a focused resolution.

Use the CLI to change state rather than editing the board. The board and ticket views are rebuilt from `.codic/state/events/`. Keep the journal, including `.highwater`, with your backups. Don't delete individual events or run Git cleanup inside `.codic/state/`. If `codic doctor` reports a journal gap, stop and recover from a complete backup before dispatching more work.

## Recording facts and clearing repair state

In declared mode the gates read recorded facts. Use `codic fact verdict`,
`codic fact integration`, `codic fact scope-check`, `codic fact attestation`,
and `codic fact check` to record them, and `codic ticket qualify` for the
claim gate. A fact is bound to the revision, contract, or evidence pair in
force when it was recorded; if the ticket moves, the old fact stops counting
and you record a fresh one. To keep integration facts honest about a moving
target branch, record the target's current commit with
`codic fact target <id> --name main --commit <sha>`; integration facts bound to
a superseded target are then refused.

Repeated failures build a repair chain. When you have fixed the underlying
cause and want a fresh attempt budget, clear it with
`codic attempts clear <id>` (a durable op; pass `--op-id` to make it
idempotent).

## Stop and restart

Stop a foreground `codic run` with Ctrl-C. For a background runner, use `codic runner stop` and check `codic runner status`. Start a fresh foreground run with `codic run --backend herdr`. The runner reads the journal to recover state; don't start a second runner against the same project.

## Amend a ticket: substantive vs procedural

A normal (`substantive`) amendment rewrites the contract, invalidates verdicts and the architectural qualification bound to the old contract digest, and fences any in-flight worker so the next attempt runs under the new contract. That is the correct cost when the substance changed.

A procedural amendment is a clarification that changes no obligation - pointing the assignment at already-captured evidence, adding a submission-discipline clause, fixing wording:

```
codic ticket amend T42 --procedural --question "clarified: use the run log already attached as evidence"
```

It updates the contract text and revision while keeping the active lease, the qualification (or maintainer override), and any recorded verdict: the digest-keyed qualification re-binds to the new digest instead of dying, so a clarification costs no architect re-scope and never orphans a running worker. The mechanism is refused outright - and tells you to amend without the flag - if the change touches the substantive core: acceptance criteria, file scope, role, ticket kind, gate definition, resource requirements, or dependencies. Evidence integrity is untouched: verdicts are bound to commits, and a procedural amendment neither clears nor re-binds them.

## Planned outages and halted launches

When a resource an agent's model depends on (`depends_on` on the model or its
provider) goes down for a planned, journalled reason - an operator drain, or
an open window on a lane whose `drains` include it - the runner pauses that
agent's inactivity accounting: no correction prompt is sent and no attempt is
fenced for silence the backend caused. The grace clocks restart when the
resource is usable again. Lease expiry and dead-session fencing are never
paused.

A launch failure that cannot succeed on the same inputs (E2BIG: the assembled
prompt exceeded the OS argument limit) halts its stage after bounded retries
and opens a decision naming the cause instead of retrying forever. Oversized
prompts normally ride the harness spool automatically; if a halt still
appears, shrink `[context]` budgets or the ticket's diff, then
`codic attempts clear <id>` re-arms the stage.

## Work with managed devices

Use `codic resources` to inspect the resource ledger. A drain suspends new reservations without preempting existing holders. A quarantined device needs verified recovery before you let new work use it. The [deployment guide](../deploy/README.md) covers hook verification, read-only queries, and what to do when admission state is unknown.

`codic window status` lists execution-scoped windows: which ticket holds a resource, with which worker session and lease epoch, and since when. A window whose ticket stopped implementing, whose lease was superseded or quarantined, or whose hold passed `window_max_hold_secs` is force-closed by reconciliation and drained through the restore hooks, so a crashed agent never leaks the lane. To release a window yourself, use the ticket's current lease identity: `codic window close <ticket> --resource <name> --worker <worker> --epoch <epoch>`. A submission refused with "open resource window" means the agent still holds a device window; close it before submitting.

For transition details, policy rules, and recovery cases, see the [operator reference](../codicil-v2/OPERATIONS.md), [configuration reference](configuration.md), and [technical specification](../codicil-v2/SPEC.md).
