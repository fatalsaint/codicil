# Codicil

A deterministic control plane for a fleet of coding agents. You describe a
project in `SPEC.md`; a temporary planning agent turns it into tickets; a
transactional scheduler claims them, launches real coding agents in isolated
Git worktrees, and moves each ticket through independent review, approval, and
a verified Git merge. State is a durable, append-only event journal, so the
fleet survives restarts and never depends on an orchestrator's memory.

`codic` is the only operator interface. Everything below runs through it.

## Requirements

- Python 3.11+ (standard library only at runtime).
- Git, with the project repository initialized and at least one commit.
- For real agents: a coding agent CLI on `PATH` (for example `opencode`) and,
  ideally, `herdr` for terminal panes and lifecycle. The tests and the
  `--backend mock` mode need neither.

## Install

Editable install (recommended while developing):

```bash
git clone <this repo> codicil
cd codicil
python -m pip install -e .
codic --version
```

Or run it in place without installing:

```bash
./bin/codic --version
```

## Quick start: a new project

Run these inside the repository you want the fleet to work on.

```bash
cd /path/to/your/repo
git init && git commit --allow-empty -m "seed"   # if not already a repo

codic init --codic .codic        # writes commented config + SPEC.md
```

`codic init` creates `.codic/` (state, laws, contracts) and scaffolds:

- `.codic/capacity.toml`  models, providers, roles, harness, coding agents
- `.codic/policy.toml`    standing authority and monetary budget
- `.codic/objectives.toml` objectives advanced by finished tickets
- `SPEC.md`               the project specification (a starter template)

It never overwrites files that already exist. Add `.codic/` to `.gitignore`.

### 1. Write the specification

Edit `SPEC.md`: what to build, constraints, and observable acceptance. A
planning agent reads it and proposes tickets; keep it small and concrete.

### 2. Configure a real agent

Edit `.codic/capacity.toml`. Uncomment and adapt the example. The essential
parts for real execution:

```toml
[pool]
global = 3

[providers.opencode]
available = true
quota = "available"          # available | exhausted | unknown

[models.impl]
family = "deepseek"
provider = "opencode"
cost = "free"                # free | local | prepaid | metered | unknown
agent_model = "opencode-go/deepseek-v4.1-flash#low"
agent = "opencode"

[models.rev]
family = "deepseek"
provider = "opencode"
cost = "free"
agent_model = "opencode-go/deepseek-v4.1-flash#low"
agent = "opencode"

[models.app]
family = "deepseek"
provider = "opencode"
cost = "free"
agent_model = "opencode-go/deepseek-v4.1-flash#low"
agent = "opencode"

[roles.implementer]
models = ["impl"]
[roles.reviewer]
models = ["rev"]
independent_of = ["implementer"]
[roles.approver]
models = ["app"]
independent_of = ["implementer", "reviewer"]

[integration]
branch = "main"
gates = ["python -m pytest -q"]   # run in the tentative merged tree

[harness]
backend = "herdr"            # herdr | mock | none
herdr_session = "myproject"  # a dedicated session, not your default pane
workspace = "codic"

[coding_agent]
default = "opencode"

[coding_agents.opencode]
launch = "opencode run"      # headless; split on spaces
model_flag = "--model"
extra_args = ["--auto"]
herdr_kind = "opencode"

# --- or use OMP (oh-my-pi) ---
# [coding_agents.omp]
# launch = "omp -p"
# model_flag = "--model"
# extra_args = ["--auto-approve", "--allow-home", "--thinking", "low"]
# herdr_kind = "omp"
# cli_model = true        # pass the role model on the CLI
# submit_enter = true     # OMP needs an explicit Enter after the prompt

[policy]
strict_family_separation = false   # false only when one model family is all you have
```

`agent_model` is the upstream model string the launcher receives. `agent` (or
`[coding_agent].default`) names the `[coding_agents.<kind>]` launcher.

Two launcher behaviors differ by agent:

- `cli_model = true` passes `--model <agent_model>` on the CLI (OMP). Without
  it, Codicil writes a per-clone `opencode.json` and the agent reads the model
  from the project (opencode).
- `submit_enter = true` sends Enter after `agent prompt` (OMP does not start
  the turn from the newline in the prompt text; opencode does).

Native completion is signalled by files in the agent's own clone:
`.codic/DONE` for an implementer and `.codic/decision` for a reviewer or
approver. Those files are inside the clone, so they never enter the commit.
opencode also finalizes on its `done` status and `DECISION:` text.

If you only have one model family, set `strict_family_separation = false`;
independence is still enforced by agent identity (an agent never reviews or
approves its own work).

### 3. Bootstrap and start

```bash
codic boot --from SPEC.md --backend herdr
```

`codic boot` runs a temporary planning agent over `SPEC.md` as a named,
visible Herdr agent, validates and applies its ticket proposals, then starts
the runner in the background (pidfile and log under `.codic/state/`). The
runner launches real agents in Herdr panes, each in its own worktree, and
advances tickets through review, approval, and a Git-verified merge into
`main`.

Watch it:

```bash
codic status            # counts by state and admission
codic board             # the full board
codic events            # the authoritative journal
codic agents            # live agents: role, ticket, model, pane
codic watch <name>      # watch one agent's live output
codic runner status     # background runner live? pid + log path
```

Stop and restart without losing state:

```bash
codic runner stop       # stop the background runner
codic runner status     # confirm stopped
codic run --backend herdr   # restart in the foreground (Ctrl-C to stop)
```

Everything is rebuilt from the journal on restart; nothing lives in memory.

## Configuration

### capacity.toml

- `[pool] global` concurrent worker slots (fungible).
- `[providers.<name>]` `available` (bool), `quota` (`available|exhausted|unknown`),
  optional `limit` and `spend_authorized`.
- `[models.<name>]` `family`, `provider`, `cost`
  (`free|local|prepaid|metered|unknown`), optional `limit`, and for real
  execution `agent_model` and `agent`.
- `[roles.<role>]` `models` (ordered eligible list), optional `limit`,
  `reserved`, `independent_of`, `resources`.
- `[integration] branch`, `gates` (commands run in the tentative merged
  tree), `timeout_secs` (bounded integration verification).
- `[harness] backend` (`herdr|mock|none`), `herdr_session`, `workspace`.
- `[coding_agent] default` and `[coding_agents.<kind>]` `launch`,
  `model_flag`, `extra_args`, `herdr_kind`.
- `[policy] strict_family_separation` (bool).
- `[notifications] command`, `timeout_secs` optional maintainer hook
  (JSON event on stdin; detached and bounded).

### policy.toml

Standing authority and a monetary budget, separate from concurrency.

```toml
[authority]
spend_classes = []        # metered cost classes runnable without asking
[amendment]
auto = "none"             # none | in_scope | all
scope_files = ["src/*"]
[budget]
metered = "deny"          # deny | allow
cap_claims = 0            # 0 = uncapped
```

Default is deny. `cost = "unknown"` is never treated as free. A metered model
runs only if its class is granted and the budget allows it.

### objectives.toml

```toml
[[objective]]
id = "m1"
title = "First milestone"
tickets = ["T1", "T2"]
acceptance = ["python3 -m pytest -q", "python3 -m app --selftest"]
resources = []                  # optional; uses the validation-resource lifecycle
role = "integrator"

[[objective]]
id = "project"
title = "Ship the product"
kind = "project"
deps = ["m1"]
spec = "SPEC.md"
acceptance = ["python3 -m app --end-to-end"]
role = "integrator"
```

Ticket progress is derived from done (accepted and integrated) work; it cannot
be faked by a status edit. An objective with `acceptance` is not met by its
ticket count: the controller creates one acceptance gate at the boundary, runs
the commands in a detached, optionally resource-bound window at the exact
integrated revision, and a temporary integrator assesses the product. A project
gate waits for its milestones. The scope digest includes the SPEC contents, so
changing the specification invalidates prior acceptance. Failed gates produce
corrective proposals and do not re-assess the same scope.

### Human decisions and notifications

`codic decisions` journals new human decisions and lists live ones. Each has a
stable `dec-<kind>-<digest>` id, severity, creation time, affected
tickets/resources, evidence and resolution actions. `codic decide <id>` acts
only on safe mechanical cases; other decisions are acknowledged and print the
action. Planner-resolvable exhaustion is `operational`, not a human decision.

Optional, bounded notification hooks live in `capacity.toml`. The command
receives one JSON event on stdin for new decisions, critical resource incidents
and project completion:

```toml
[notifications]
command = "notify-send codic"
timeout_secs = 30
```

Delivery is detached, deduplicated across restarts by a journaled intent, and
failure is ignored by engineering work.

### laws/*.md

Laws are versioned Markdown with front matter. Three kinds:

- `mechanical` enforced by code (currently `max_attempts`). Fails closed on an
  unknown rule.
- `judgment` supplied to agent prompts; reviewers cite them.
- `authority` mechanically enforced (currently `spending_class`, which caps
  permitted cost classes).

```markdown
---
id: AUTH-003
revision: 1
kind: authority
enforcement:
  rule: spending_class
  allowed: [free, local]
---
Do not escalate to metered capacity without approval.
```

Validate and inspect:

```bash
codic law validate my-law.md
codic law explain AUTH-003
codic law list
codic law apply            # record the current law revision
```

## Commands

| Command | Purpose |
|---|---|
| `codic init` | scaffold `.codic/`, config templates, `SPEC.md` |
| `codic boot --from SPEC.md [--plan PLAN.md] [--backend herdr]` | plan from spec, then run |
| `codic planner` | run the planning agent on the current spec, propose, exit |
| `codic plan --from SPEC.md [--apply]` | preview or apply planner proposals |
| `codic run --backend herdr` | foreground runner |
| `codic runner status|stop` | background runner control |
| `codic start|pause|resume|drain|stop` | fleet admission |
| `codic status` / `codic board` / `codic events` | observe |
| `codic ticket add|show|amend|priority|prioritize` | author and adjust work, including priority class |
| `codic claim` / `codic submit` | manual worker protocol |
| `codic verdict` / `codic approve` | independent review and approval |
| `codic requeue|hold|resume|cancel` | maintainer lifecycle |
| `codic objectives` / `codic decisions` / `codic decide <id>` | progress and stable human decisions |
| `codic blockers` | actionable human decisions (non-zero exit if any) |
| `codic resources` / `codic resource drain|resume` | external resources |
| `codic law list|apply|history|validate|explain` | laws |
| `codic policy [show|validate]` | authority and budget |
| `codic reconcile --backend herdr` | classify external sessions against the journal |
| `codic doctor` | one-shot recovery report |
| `codic migrate --from EXPORT [--apply]` | import a V1 ticket export |
| `codic migrate --legacy V1 [--apply] [--force]` | import a V1 `.codic` (config, laws, open tickets) |

## Migrating a legacy installation

A V1 install (`main` branch) keeps `codic.toml`, the curated `## Law` section
of `state/STATE.md`, and ticket files under `state/queue/<state>/`. Import it:

```bash
codic migrate --legacy /path/to/repo            # dry run, prints the mapping
codic migrate --legacy /path/to/repo --apply    # write V2 files and propose
```

The legacy tree is read-only. Mapping:

- `[agents.*]` and `[llm].model` become `models`/`providers`/`roles` and
  `pool.global` in `capacity.toml`; launchers get V2 flags (OMP gets
  `cli_model` and `submit_enter`).
- `[harness]` becomes `[harness]`; `tmux` maps to `none` because V2 has no
  tmux backend.
- Each current Law line becomes `laws/LEGACY-NNN.md` as a `judgment` law. The
  ledger is history, not law, and is not imported.
- Open tickets (`ready`, `doing`, `review`, `reviewed`, `held`, `blocked`)
  become proposed tickets preserving files, acceptance, and `blocked-by`.
  Done tickets are reported and skipped: V2 requires accepted+integrated
  evidence, not a status flag.
- Imported tickets are grouped under the `legacy` objective.

`--apply` never overwrites an existing `capacity.toml`, `policy.toml`, or law
unless `--force`; ticket import is idempotent. The dry-run report names
missing models, synthesized providers, assumed `free` cost classes, dropped
dangling dependencies, write-scope conflicts, unsupported roles
(`orchestrator`, `supervisor`), and each skipped ticket. Evidence, runs,
dispatch state, skills, gates, and scenarios stay behind; they have no V2
equivalent. Held and blocked V1 tickets arrive as proposed; re-hold them after
import if that state matters.

## How a ticket moves

```
proposed -> implementing -> review_ready -> approval_ready -> merge_ready -> merging -> done
```

- A claim reserves a worker slot and pins the contract, model, and lease epoch.
- The implementer works in an isolated worktree, on a `codic/<ticket>-e<epoch>`
  branch. The harness commits and records a content-addressed evidence digest.
- Review and approval are bound to the exact commit, contract, and evidence. A
  changed contract or commit invalidates a stale verdict.
- Before merge, the changed paths are checked against the ticket's declared
  `files`; a change outside scope fails closed.
- The controller constructs a tentative merge in an isolated clone of the
  actual target HEAD, runs `[integration].gates` against that merged tree, and
  publishes with a compare-and-swap only if gates pass and HEAD is unchanged.
- Merge is serialized per target branch and verified against real Git history
  before a ticket is marked done. Gate output is durable evidence on failure.

An agent never reviews or approves its own work; the controller refuses it by
identity. When `strict_family_separation` is on, the reviewer and approver model
families must also differ.

## Real agents and failure modes

Real execution is fail-closed. `codic run --backend herdr` and `codic boot`
refuse to start if any role model lacks `agent_model` or a launcher; they never
silently fall back to mock workers or a mock merge. The `mock` backend exists
for tests and offline demos only and must be selected explicitly.

The agent driver passes each role its skill (`codicil-v2/skills/<role>.md`) and
the applicable laws, then records the outcome through the same CLI the mock
worker uses. Mechanical laws are enforced by the controller, never by the model.

## State layout

```
.codic/
  capacity.toml  policy.toml  objectives.toml
  laws/            versioned law documents
  contracts/       immutable ticket contracts
  state/
    events/        authoritative append-only journal (one JSON per seq)
    evidence/      content-addressed evidence
    worktrees/     isolated per-ticket Git worktrees (gitignored with .codic)
    tickets/       regenerated projections
    BOARD.md       regenerated board
```

`state/events` is the only truth. `BOARD.md` and `state/tickets` are
regenerated; editing them is not a transition.

## Development

```bash
python -m pytest -q        # or: python tests/test_mN.py
```

The suite runs against the deterministic mock backend (real journal, locking,
leases, and recovery; simulated agents and merge). `--backend mock` is the only
way to get simulated execution.

## Limitations

- Single writer on one host and one filesystem; the lock is an advisory `flock`.
- Codicil is cooperative, not a sandbox. Role authority and fencing stop a
  confused agent, not a hostile process with shell access.
- `git worktree` and the merge are serialized; very large monorepos will feel
  the per-ticket worktree cost.
- The optional TUI is not implemented; the CLI is the interface.

## License

MIT. See `LICENSE`.
