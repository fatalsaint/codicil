# Quickstart: a fleet in ten minutes

This walks one full cycle: init, launch, two independent implementations,
independent review, accepted integration, orchestrator replacement, and
recovery from disk. No prior reading required; SPEC.md is the reference,
this is the ride.

## 0. Install

```bash
cd /path/to/your/repo
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git .codic
.codic/bin/codic init --backend none     # or herdr/tmux if installed
```

`--backend none` runs the whole state machine with no terminal harness:
every command below works identically; only agent launching differs.

## 1. Write the law and the objectives

`STATE.md` is the whole current truth an agent reads at boot. Keep it small:

```bash
$EDITOR .codic/state/STATE.md     # ## Law: a few lines, each with its
                                  # counterexample clause; ## Objectives:
                                  # what "forward" means for this project
```

## 2. Boot the orchestrator

```bash
codic launch orchestrator         # herdr/tmux: a named agent boots with
                                  # Law + board + open work as its manifest
```

With `--backend none`, you play the orchestrator by hand — every command it
would run is a `codic` subcommand.

## 3. Two independent implementation assignments

```bash
codic ticket new 1 --role implementer --title "parser: reject bad dates" \
  --question "Make parse_date reject 2026-13-01 with exit 2?" \
  --accept "pytest tests/test_parser.py green" --files "src/parser.py,tests/**"
codic ticket new 2 --role implementer --title "cli: exit codes" \
  --question "Give the CLI distinct exit codes for usage vs data errors?" \
  --accept "codic --help exits 0; bad flag exits 2" --files "src/cli.py"
```

The contract is the ticket: question, acceptance, files. A worker never
needs chat history. Independent tickets get independent sessions; the
board shows both as ready.

```bash
codic dispatch 1 --delta "implement per contract" --send impl1
codic dispatch 2 --delta "implement per contract" --send impl2
```

## 4. Independent review

The implementer reports; a *different* slot reviews. The producer never
judges its own result:

```bash
codic ticket move 1 review
codic verdict 1 accept --commit "$(git rev-parse HEAD)" --model <reviewer-model>
```

`codic verdict` writes the evidence file itself: status line, exact commit,
model, and the sha256 of the ticket contract reviewed. Edit a ticket after
review and `codic check` invalidates the verdict (I14). Rejects are counted;
two rejects at an unchanged contract refuse a third paid session.

## 5. Accepted integration

```bash
codic ticket move 1 done
codic ledger add maintainer "ticket 1 landed" "commit abc123, verdict accepted"
codic verdict 1 accept --commit abc123 --model m --advance 1   # optional:
                                  # this accepted revision advances objective 1
```

`--advance N` records a verdict-backed advancement event: the only evidence
that resets an objective's progress clock. Coverage is not advancement, and
landing tickets is not progress — `codic board` shows the difference.

## 6. Orchestrator replacement

Sessions are disposable; state is not. When the orchestrator's epoch expires
(age, wakes, or superseded Law), the next wake rotates it:

```bash
codic epoch rotate orchestrator
```

The successor boots from a manifest built off disk — Law, board, running
jobs, unacknowledged completions, open asks — not from the predecessor's
memory. Handoff is state, not memory.

## 7. Recovery from authoritative state

Kill every pane, lose every transcript. Recovery is:

```bash
codic status      # board, jobs, unacknowledged completions, open asks
codic check       # the twenty-four invariants: is the state itself honest?
codic launch orchestrator
```

Nothing lives anywhere else. If `check` is green, the fleet can rebuild
every agent from `.codic/state/` alone.

## Detached jobs that outlive sessions

```bash
codic run --wake orchestrator --ticket 2 --deadline 3600 -- make build
codic jobs                    # exit, age, ticket, ack state
codic jobs --ack j1733...     # after reading a finished result
```

Completion lands in a durable result file before any notification is
attempted; a wake that reaches nobody delays orientation instead of
destroying it, and finished-unacknowledged jobs surface at every boot
until someone acks them.

## Next

- `OPERATIONS.md` — the day-to-day guide.
- `docs/economical-fleets.md` — keeping metered fleets affordable.
- `SPEC.md` — why every mechanism above refuses the way it does.
