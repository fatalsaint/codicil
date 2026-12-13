# Operating Codicil

Run these commands from the managed Git repository. If your state lives elsewhere, put `--codic /path/to/state-root` before the subcommand. Use `codic --help` for the full command list and `codic <command> --help` for arguments.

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

## Stop and restart

Stop a foreground `codic run` with Ctrl-C. For a background runner, use `codic runner stop` and check `codic runner status`. Start a fresh foreground run with `codic run --backend herdr`. The runner reads the journal to recover state; don't start a second runner against the same project.

## Work with managed devices

Use `codic resources` to inspect the resource ledger. A drain suspends new reservations without preempting existing holders. A quarantined device needs verified recovery before you let new work use it. The [deployment guide](../deploy/README.md) covers hook verification, read-only queries, and what to do when admission state is unknown.

For transition details, policy rules, and recovery cases, see the [operator reference](../codicil-v2/OPERATIONS.md), [configuration reference](configuration.md), and [technical specification](../codicil-v2/SPEC.md).
