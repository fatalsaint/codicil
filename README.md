# Codicil

A state architecture for fleets of coding agents. Clone it into any repository
as `.codic/`, gitignore it, and every agent session boots from disk instead of
from a transcript.

A codicil is the legal instrument that changes a ruling while the archive keeps
the superseded text. That is exactly what this is: current law lives in one
small curated file, every superseded ruling stays in an append-only ledger, and
no agent session is ever oriented by a summary of prior chat.

`codic` is not an agent loop, not a task runner, and not a prompt library. It
answers three questions: what must an agent read when it starts, where current
truth lives so a superseded ruling can never be mistaken for an active one, and
who decides whether work is accepted so the party producing a result is never
the sole party judging it. Start with the
[quickstart](docs/quickstart.md) — init to recovery in ten minutes; the full
spec is [SPEC.md](SPEC.md) (the spec's `fleet-board`/`fleet-check` tools are
implemented as `codic board`/`codic check`); the day-to-day guide is
[OPERATIONS.md](OPERATIONS.md); keeping metered fleets affordable is
[economical-fleets.md](docs/economical-fleets.md).

## Install

Requires Python 3.11+ (stdlib only, no install step).

```bash
cd /path/to/any/repo
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git .codic
.codic/bin/codic init
```

(If the clone lives elsewhere — a GitHub mirror, an internal forge — point
`git clone` at it; `codic harness audit --remote` works against any remote.)

`codic init` does five things:

1. Writes `.codic/codic.toml` (your bindings: coding agent, harness, per-role
   models and counts) from the annotated template.
2. Scaffolds the state tree under `.codic/state/`: `STATE.md` (L0 law +
   generated census), `NOTES.md` (append-only ledger, seeded with `[L1]`),
   `queue/{ready,doing,review,reviewed,held,blocked,done}/`, `skills/`,
   `gates/`, `scenarios/`, `evidence/`, `dispatch/`, `runs/`, `reports/`.
3. Gives `state/` its own git history. The ledger is only as trustworthy as
   its history, and the outer repo never sees any of it: init adds `.codic/`
   to the repo's `.gitignore`, so active worker and agent state stays out of
   the project's tracked tree.
4. Declares one budgeted skill file per role (`state/skills/*.md`).
5. Appends the boot rule to your `AGENTS.md`/`CLAUDE.md` if present (opt out
   with `--no-agents-md`), then runs `codic board` and `codic check`.

HERDR first: with
[herdr](https://github.com/herdrdev/herdr) in `PATH` you get named agents with
lifecycle states (`idle/working/blocked/done`); tmux is a degraded second;
`backend = "none"` keeps tickets, board, and check usable with no harness at
all.

## The shape of it

```
repo/
  .gitignore                  # contains: .codic/
  AGENTS.md                   # boot rule wired in by init
  .codic/                     # this repo, cloned; outer repo ignores it
    codic.toml                # your bindings (untracked by the harness repo)
    bin/codic                 # the CLI
    state/                    # own git history; bulk (evidence, runs) ignored
      STATE.md                # L0: ## Law (curated, ≤2048 tok) + ## Census (generated, ≤1024)
      NOTES.md                # ledger: append-only forever, [L1], [L2], ...
      queue/                  # directory IS state: ready doing review reviewed held blocked done
        BOARD.md              # L1: one row per ticket, ≤8192 tok, generated
      skills/<role>.md        # the skill layer: operational knowledge per role
      gates/pins.toml         # frozen gates: sha256 per gate script
      scenarios/              # holdout predicates, invisible to implementers
      evidence/ dispatch/ runs/ reports/ resources/
```

Three zoom levels. An agent boots at L0 plus its role skill and expands
downward by id, never sideways. Law is edited in place and cites the ledger;
the ledger is append-only and never edited. A ruling that changes gets a new
ledger entry with `Supersedes: [Lxxx]` and an in-place Law edit (SPEC 6.3).

## Where contracts come from

Codicil checks contracts; it does not write them. A ticket with a vague
question is visibly broken at admission and still broken. The recommended
setup splits design-time from run-time:

1. **Write the spec with a design-time tool.** EGM
   ([google/elephant-goldfish-model](https://github.com/google/elephant-goldfish-model)),
   [Spec Kit](https://github.com/github/spec-kit),
   [OpenSpec](https://github.com/Fission-AI/OpenSpec), or
   [Superpowers](https://github.com/obra/superpowers) — or the lightweight
   `grill-me` → `to-spec` pair from
   [mattpocock/skills](https://github.com/mattpocock/skills), where one skill
   interrogates you until the intent stops being vague and the other turns
   the answers into a spec. Anything that produces a written, reviewed
   `SPEC.md` works; the tool is a per-repo binding, not a dependency.
2. **Point the orchestrator at it.**
   `codic prompt orchestrator "decompose SPEC.md into tickets: contracts cite
   the spec section, acceptance lines name commands"`. The architect role
   hardens each contract; the board shows the whole decomposition before any
   dispatch happens.
3. **Deploy and run.** `codic launch <role>` per `codic.toml`, then dispatch,
   report, gate. From here the fleet's state is the record; the spec is just
   another artifact tickets cite.

Those frameworks govern design-time: what to build, how to specify it. Codicil
governs run-time: who is doing what, what was proven, who must be woken. They
compose; they are not alternatives. The spec's acceptance criteria become
ticket `acceptance:` lines, its risky invariants become pinned gates, and the
predicates you do not want implementers to see become scenarios.

## Config

`codic.toml` binds the pattern to your repo:

```toml
[harness]
backend = "herdr"        # herdr (first-class) | tmux | none
launch_mode = "pane"     # how new agents are placed: pane | tab | window

[coding_agent]
default = "omp"          # omp | claude | codex | opencode | your own launcher

[llm]
model = "..."            # fleet-wide default model
env = {}                 # provider env for launched agents

[agents.implementer]     # per agent type: count (hard cap, I17), coding agent, model, args
count = 3
agent = "omp"
model = "some-fast-model"
args = []                # extra native args; {model} is substituted

[agents.reviewer]
count = 1
agent = "claude"
model = "some-strong-model"

[agents.architect]
count = 1
```

`launch_mode` maps onto herdr topology: `pane` splits the calling pane, `tab`
creates a tab in the current workspace, `window` creates a workspace. Per-role
`model`/`agent` reach the launcher via its `model_flag`; `herdr_kind` gives
lifecycle-state recognition. Unknown coding agents are one table away:

```toml
[coding_agents.myagent]
launch = "myagent"
model_flag = "--model"
herdr_kind = ""          # "" -> launched as a plain command, no lifecycle states
```

## Daily loop

```bash
codic status                      # roster, resources, running jobs
codic sweep                       # claimed work: report landed? silent slots: what they're saying
codic ticket new 7 --role implementer --title "add retry to client" \
  --question "Does the client retry 503s with backoff?" \
  --file src/client.py --accept "pytest tests/test_retry.py"
codic ticket move 7 doing         # admit work
codic dispatch 7 --delta "first dispatch" --send impl1   # arms a 30-min silence watchdog
codic report 7 done --as impl1 "all green; evidence state/evidence/7/run.md"   # the worker runs this: wakes you, disarms the watch
codic merge next                  # land the oldest reviewed worktree under the merge lock (6.7)
codic prompt orchestrator "why is ticket 7 still in doing?" --wait
codic watch arm impl1 --why "ticket 7"   # arm manually for any other waiting turn
codic watch cancel wd1763000000          # only for agents that report some other way
codic gate pin scripts/e2e.sh     # freeze a gate you trust
codic gate run e2e                # hash-verified before it may be quoted
codic run --wake orchestrator -- make -j8 bench   # detached job, wakes by name
codic run --wake orchestrator --ticket 7 --deadline 3600 -- make -j8 bench  # attributable, overdue wakes with the log tail
codic jobs                        # running/finished jobs: exit, age, ticket, deadline
codic window open rig-a --ticket 7 --as orchestrator  # exclusive-resource admission bound to contract + governance (6.11)
codic window close rig-a          # finalization is never refused, even mid-incident
codic harness audit --remote origin   # install identity vs upstream (6.12); I22 refuses new authority on drift
codic ticket new 42 --parent 41 ...   # lineage: the package pays for its investigation once (6.13)
codic verdict 42 accept --commit SHA --advance 1   # verdict-backed advancement event (6.15)
codic law audit                       # every law line classified, every mechanism exists (6.16)
codic epoch status                # bounded orchestrator sessions (6.9); [epoch] config, off by default
codic epoch rotate                # force a rotation: handoff is state, not memory
codic ledger --title "window policy" --supersedes L4 --body "..."
codic board && codic check        # publish + enforce; CI runs check on every push
```

`codic check` enforces the twenty-four invariants (SPEC 7): budgets, citations,
ledger append-only via prefix hash chain, ticket schema, gate pins, no
pane-id/pid addressing anywhere (names are the contract, R2), verdicts on done
tickets, no holdout predicate in any implementer-visible path, census equals
directories, roster names resolve, dispatch templates generated and capped,
every law line carrying citation + owner + counterexample clause. A fleet that
cannot pass its own checker is not running this pattern, it is running vibes.

## Commands

| command | purpose |
| --- | --- |
| `init` | scaffold state, config, gitignore + AGENTS.md wiring |
| `board` | regenerate BOARD.md + Census; fails on unparseable tickets or budget violations |
| `check` | enforce I1–I12; exit nonzero on any violation |
| `status` | roster with live harness state, resources, detached jobs |
| `launch <role>` | start a named agent per config (mode, agent, model from codic.toml) |
| `prompt <name> <text>` / `read <name>` | dispatch and audit by name only |
| `stop <name>` / `forget <name>` | close a launched agent / drop a stale roster entry |
| `ticket new/move/show` | ticket lifecycle; directory move is the transition |
| `dispatch <id>` | generate the dispatch (ticket id + delta + budget, capped) and optionally send |
| `report <id> done\|blocked --as <slot> "<line>"` | the worker's completion signal: wakes the orchestrator, disarms its watchdog, files to `state/reports/` |
| `ledger` / `law add` | append ledger entries; append shape-checked law lines |
| `gate pin/check/run` | frozen gates with sha256 pins |
| `scenario new/retire/list` | holdout scenarios |
| `run --wake <name> -- <cmd>` | detached job with wake registration before launch |
| `watch arm/cancel/list` | silence watchdog: if an agent has not reported in 30 min, wake the orchestrator with its live state |
| `config` | print resolved config |

## What Codicil guarantees, and what it does not

Codicil's enforcement is deterministic and mechanical — `codic check` refuses,
the fence refuses, admission is `O_EXCL`-atomic — but it runs inside one trust
domain: the user account that owns the state tree.

- **Cooperative, not adversarial.** Role authorization (`[authz]`), fencing,
  and epoch expiry stop a misconfigured or confused agent. They do not and
  cannot stop a hostile process with shell or filesystem access to the state
  tree; OS isolation is the layer for that, and no Codicil flag changes this.
- **Detection, not prevention.** Harness integrity (I22) compares the install
  tree to its clone HEAD; the maintainer-approved anchor
  (`state/gates/harness.toml`) catches a HEAD the fleet moved itself; only
  `codic harness audit --remote` compares against an identity the fleet
  cannot rewrite. All three detect. None prevents a write.
- **Strict mode is opt-in.** `[authz] strict = true` requires consequential
  mutations to name a roster-recognized slot whose role is listed;
  `CODIC_MAINTAINER=1` keeps maintainer operation working. Default mode is
  unchanged and permissive by design.
- **Concurrent writers are safe on one host.** Rewrites are tmp+rename atomic;
  check-then-mutate sequences hold one `flock` per domain
  (`state/locks/`). There is no database and no distributed locking; two
  machines sharing one state tree over a network filesystem is out of scope.

## Honest limits

- Single-human boxes: holdout isolation is directory location plus dispatch
  discipline, not sandboxing. `codic check` I8 greps for leaks; it cannot
  prevent an implementer from being shown a predicate in a prompt.
- Token budgets are enforced with a deterministic chars/4 estimate, not a
  model-specific tokenizer.
- Sub-second feedback loops need no resource windows; skip that ceremony.
- The pattern does not make a bad ticket contract executable. It makes an
  incomplete contract visible at admission instead of at hour nine. For the
  contract itself, bring a design-time tool: see "Where contracts come from".

## License

MIT. See [LICENSE](LICENSE).
