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

- `.codic/capacity.toml`   models, providers, roles, resources, harness
- `.codic/policy.toml`     standing authority and monetary budget
- `.codic/objectives.toml` milestones and the project acceptance gate
- `SPEC.md`                the project specification (a starter template)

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

[roles.integrator]
models = ["app"]             # temporary acceptance reviewer at gates

[roles.architect]            # optional: opportunistic ticket scoping
models = ["app"]

[integration]
branch = "main"
gates = ["python -m pytest -q"]   # run in the tentative merged tree

[harness]
backend = "herdr"            # herdr | mock | none
herdr_session = "myproject"  # a dedicated session, not your default pane
workspace = "codic"
idle_grace_secs = 120        # settled agent without a submission gets one
correction_grace_secs = 120  # correction, then the attempt is fenced
# lease_ttl_secs = 3600      # raise for multi-hour gate sequences (#161)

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
- `variant_probe` verifies, instead of trusts, the `#variant` in a route: the
  probe command answers with the variant the agent actually ran, and a
  mismatch is journalled as `model.degraded` so a specialist session running
  below its configured effort is visible, not silent.

Completion is lifecycle-reconciled, never marker-polled. Each stage ends only
when its journal transition lands: implementers commit nothing (the controller
builds the `submit` from the settled clone), and reviewers, approvers and gate
integrators run the `codic verdict|approve|accept` command their prompt
embeds, with identity, commit, epoch and op-id already fixed. Herdr's agent
state drives recovery: an agent that settles without submitting gets one
correction request after `idle_grace_secs` and is fenced after
`correction_grace_secs`; an exited agent is fenced on the next tick. An
attempt that ends with a completely untouched tree gets one corrective
protocol turn on the same lease - a fresh session in the same worktree,
required to end with finished work or an explicit `attempt-fail` - before
the attempt is burned (#159). A missing submission is a protocol failure,
never an engineering rejection.

An optional architect stage closes the gap between the booter's generic
tickets and the implementer's guesses. When `[roles.architect]` names models,
a tick that would otherwise idle a slot launches one short-lived architect
session for exactly one proposed ticket: it explores the checkout read-only
and records an implementation plan (what to read, the change steps, risks,
how to verify each acceptance criterion) with `codic ticket scope`. The plan
travels with the ticket as advice - the implementer prompt carries it, the
contract still wins. Scoping runs strictly last, never gates a claim, and a
ticket whose scoping keeps failing simply proceeds on its contract; unset the
role and the stage disappears.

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

All configuration lives under `.codic/`; `codic init` writes fully commented
templates. Loading fails closed: unknown model/provider/profile references,
unknown enums, unknown profile keys and negative bounds are rejected at load,
never silently defaulted.

### capacity.toml

Pool, models, providers, roles, external resources, integration, harness and
launchers.

#### `[pool]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `global` | int | unset = unlimited | Concurrent worker slots (fungible; derived from journal leases, not counters). |

#### `[providers.<name>]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `available` | bool | `true` | `false` holds all work for this provider's models. |
| `quota` | `available` \| `exhausted` \| `unknown` | `unknown` | `exhausted` holds dependent work; `unknown` is never treated as a balance to enforce. |
| `limit` | int | unlimited | Concurrent workers on this provider. |
| `spend_authorized` | bool | `false` | Standing authorization for paid models on this provider (see `[budget]` in `policy.toml`). |
| `depends_on` | list of resource names | `[]` | Managed resources (for example a local inference service) every worker on this provider holds for its lifetime. |

#### `[models.<name>]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `family` | string | — | Model lineage used for independence separation. |
| `provider` | string | — | Must name a configured provider. |
| `cost` | `free` \| `local` \| `prepaid` \| `metered` \| `unknown` | `free` unless `paid` | `unknown` is never treated as free; any non-free class requires spending authority. |
| `limit` | int | unlimited | Concurrent workers on this model. |
| `agent_model` | string | — | Upstream model string the launcher receives. Required for real execution. |
| `agent` | string | `[coding_agent].default` | Names the `[coding_agents.<kind>]` launcher. |
| `paid` | bool | `false` | Forces the `metered` class when `cost` is omitted. |
| `depends_on` | list of resource names | `[]` | Resources every worker on this model holds. |

#### `[roles.<name>]`

Recognized roles: `implementer`, `reviewer`, `approver`, `integrator`
(temporary acceptance reviewer), `architect` (optional; opportunistic ticket
scoping, described under step 2). The planner reuses the `planner`/`architect`/
`implementer` model configuration.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `models` | ordered list of model names | — | Eligible models, tried in order. Unknown names are rejected. |
| `limit` | int | unlimited | Concurrent workers in this role. |
| `reserved` | int | `0` | Slots of `pool.global` set aside for the role before it shares the rest. |
| `independent_of` | list of roles | `[]` | Whose model family (and agent identity) this role must differ from. |
| `resources` | list of resource names | `[]` | Reserved atomically with every claim in this role. |

#### `[resources.<name>]` — managed external resources

Generic external capacity (devices, local inference services). Reservations are
journal-backed; validation windows drain, execute, restore and verify.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `capacity` | int | `1` | Concurrent holders. |
| `exclusive` | bool | `false` | Forces capacity 1 for validation windows. |
| `depends_on` | list | `[]` | Resources required transitively with this one. |
| `drains` | list | `[]` | Resources a window on this resource suspends and drains first. |
| `hooks.pre_exec` | list of commands | `[]` | Run inside the window before the workload. |
| `hooks.restore` | list of commands | `[]` | Run after the workload (also on failure, timeout, cancel). |
| `hooks.health` | list of commands | `[]` | Verified after restore; unverifiable restoration quarantines the resource. |
| `recovery_deadline_secs` | int | `300` | Deadline for restoration before fencing. |

##### Hook inputs and the authenticated handoff (#248)

Pre-exec hooks and window workloads run with the holder ticket's state as
explicit inputs, signed by the supervisor. Nothing here is guesswork: do
not default the epoch, do not trust a mirror.

| Variable | Content |
|---|---|
| `CODIC_HANDOFF` | base64 canonical-JSON payload: ticket, epoch, resource, issuer, issued_at, ticket_quarantined, resource_phase, drained, drain_by, drain_reason |
| `CODIC_HANDOFF_SIG` | HMAC-SHA256 of the payload, keyed with the controller's `state/handoff.key` (0600, created on first use) |
| `CODIC_TICKET` / `CODIC_EPOCH` / `CODIC_RESOURCE` / `CODIC_ISSUER` | the same fields plainly (`CODIC_ISSUER` is `supervisor:runner`) |
| `CODIC_QUARANTINE` | JSON: ticket quarantine, resource phase, drained, drain metadata at issue time |

Verify before acting on a handoff, especially on a remote host:

```
codic handoff verify "$CODIC_HANDOFF" --sig "$CODIC_HANDOFF_SIG"   # 0 = ok; 1 = refused
```

The reply JSON records the reason for every refusal: `signature` (forged
or tampered), `stale-epoch` / `future-epoch` (the lease turned over since
issue - replays die here), `quarantine-drift`, `fenced-since-issue`,
`drain-drift`, `unknown-ticket`, `malformed`. The check re-reads the
authoritative journal; a validly-signed snapshot of stale state is still
refused.

For hooks and watchdogs that must decide (not just correlate), query the
ledger directly. It fails CLOSED: exit 2 means "could not read state",
which must never be treated as "not fenced":

```
codic query admission gpu0 --admit    # 0 admit, 1 deny (drained/fenced), 2 unknown
```

Restore/health hooks should NOT require a handoff: restoration is
unconditional; the handoff is an input, never a precondition for making
the device safe. Deployment shape for putting journal and hooks beyond
same-UID workers' reach: `deploy/README.md`.

#### `[integration]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `branch` | string | `main` | Merge target. |
| `gates` | list of commands | `[]` | Run in the tentative merged tree (an isolated clone of the real target HEAD). |
| `submission_gates` | list of commands | the `gates` list | Fast deterministic checks the harness re-runs on the committed tree at submission; the result and exact commit are attested into the evidence, and a failure fails the attempt instead of spending a review and integration cycle. Unset means full parity with integration; narrow it to a fast subset when some gates are slow (#156). |
| `timeout_secs` | int | `300` | Bounded integration verification. |

#### `[harness]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `backend` | `herdr` \| `mock` \| `none` | — | `herdr` for native panes and lifecycle; `mock` for tests; `none` for process-only. |
| `herdr_session` | string | `""` | Dedicated Herdr session for owned panes — never your default session. |
| `workspace` | string | `codic` | Workspace the backend creates panes in. |
| `idle_grace_secs` | int | `120` | Idle time (no valid submission) before one bounded correction request. Long tool runs (`working`) reset the window. |
| `correction_grace_secs` | int | `120` | Additional time after the correction before the attempt is fenced (protocol failure: repair/requeue, never a reject verdict). Lease expiry remains the last-resort fallback. |
| `lease_ttl_secs` | int | `3600` | Attempt lease length. The runner renews it every third of the TTL while a session is proven alive (`ticket.heartbeat` events, windowed and deduplicated), so long gate sequences keep their lease; headless workers renew from their own thread. Expiry is reserved for dead harnesses. |

#### `[coding_agent]` / `[coding_agents.<kind>]`

`[coding_agent] default` names the launcher a model uses when it sets no
`agent`. Each `[coding_agents.<kind>]`:

| Key | Type | Default | Meaning |
|---|---|---|---|
| `launch` | string | — | Headless launch command, split on whitespace; the prompt is delivered to it. Required for real execution. |
| `model_flag` | string | `""` | Flag paired with the model (used when `cli_model = true`). |
| `extra_args` | list | `[]` | Appended to the launch command. |
| `herdr_kind` | string | `""` | Herdr agent kind tag for the pane (typing/lifecycle detection). |
| `cli_model` | bool | `false` | Pass `model_flag <agent_model>` on the CLI (OMP, claude, codex). Otherwise Codicil writes a per-clone `opencode.json`. |
| `submit_enter` | bool | `false` | Send an explicit Enter after `agent prompt` (OMP needs it; opencode does not). |
| `variant_probe` | command template | unset | Verify the effective model variant of a live session (issue #160). Placeholders `{name} {cwd} {repo} {model} {requested}`; the command prints the variant the agent actually recorded, or nothing/`unknown` while no assistant message exists. One verdict per session; a mismatch journals `model.degraded`, surfaced in `codic status` and `codic agents`. Best-effort: five misses and the probe is dropped, engineering is never gated on instrumentation. |

#### `[policy]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `strict_family_separation` | bool | `true` | Reviewer and approver model families must differ from the parties they are independent of. Set `false` only when one family is all you have; identity independence still applies. |

#### `[[pairings]]` — explicit independence decisions

Optional list of maintainer decisions that override inferred model ancestry:

```toml
[[pairings]]
actor = "rev"                # model name, "family:<name>", or "*"
target = "impl"              # same forms
decision = "permitted"       # permitted | prohibited
```

The first matching rule wins. `prohibited` is never overridden; `permitted`
authorizes the review without the family check.

#### `[priority]` — named priority classes

Higher values run first. Priority orders eligible work; it never bypasses
dependencies, capacity, independence, policy or spending authority.

```toml
[priority]
default = "normal"           # MUST be "normal"

[priority.classes]
low = -100
normal = 0                   # MUST exist
high = 100
urgent = 1000
```

#### `[profile]` — execution profiles (capability tiers)

A profile restricts which models may do the work (priority only orders it).
Stage lists are ordered preferences intersected with the role's models; a
profile never widens role eligibility and never silently downgrades.

```toml
[profile]
default = "standard"
max_escalations = 1          # bounded upgrades after substantive failures

[profile.classes.standard]
implementation = ["impl"]    # omit a stage to keep the role default
review = ["rev"]
approval = ["app"]
escalate_to = "deep"         # optional; absent ends the chain

[profile.classes.deep]
implementation = ["impl"]
review = ["rev"]
approval = ["app"]
```

Valid keys per class: `implementation`, `review`, `approval`, `escalate_to`.
Anything else is rejected.

#### `[notifications]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `command` | string | `""` | Receives one JSON event on stdin for new decisions, critical resource incidents and project completion. Detached, deduplicated by a journaled intent; failure never blocks engineering work. |
| `timeout_secs` | int | `30` | Bounded delivery. |

### policy.toml

Standing authority and a monetary budget, separate from concurrency. Default
is deny. `cost = "unknown"` is never treated as free; a metered model runs
only if its class is granted and the budget allows.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `authority.spend_classes` | list of cost classes | `[]` | Metered classes runnable without asking (for example `["prepaid"]`). |
| `amendment.auto` | `none` \| `in_scope` \| `all` | `none` | Which planner ticket amendments apply under standing authority. |
| `amendment.scope_files` | list of globs | `[]` | Scope used by `in_scope`. |
| `budget.metered` | `deny` \| `allow` | `deny` | Whether metered claims run at all. |
| `budget.cap_claims` | int | `0` = uncapped | Maximum concurrent metered claims when allowed. |
| `budget.require_cap` | bool | `false` | Metered claims refuse unless a `[budget.caps.*]` entry matches (default deny). |
| `budget.currency` | `USD` | `USD` | The only supported cap currency. |
| `scope.protected` | list of globs | `[]` | Write paths no dynamic reservation may grant (requirements, policy, controller state). Expanding into them requires a maintainer amendment. |

`[budget.caps.<name>]` entries are bounded, revocable spend authorizations.
A claim reserves the selected model's `est_usd` against the matching window
instance; actual cost is recorded from the harness, never from agent output.

| Key | Type | Default | Meaning |
|---|---|---|---|
| `ticket` / `profile` / `models` | str / str / list | unset = any | Scoping; a set field must match exactly. |
| `limit_usd` | float > 0 | unset | Monetary ceiling for the window. |
| `limit_tokens` | int > 0 | unset | Secondary ceiling where tokens are reliable. |
| `window` | `assignment` \| `ticket` \| `day` | `assignment` | Spend aggregation window. |
| `on_exhaustion` | `stop` \| `quarantine` \| `refuse` | `stop` | End the agent and fence the attempt; additionally hold the ticket for a maintainer; or only refuse the next admission. |
| `allow_unknown` | bool | `false` | Admit when no cost reader exists for the agent kind. Unreadable cost otherwise fails closed. |

### objectives.toml

```toml
[[objective]]
id = "m1"
title = "First milestone"
tickets = ["T1", "T2"]
kind = "milestone"                 # milestone | project
acceptance = ["python3 -m pytest -q", "python3 -m app --selftest"]
resources = []                     # optional contested resources
role = "integrator"                # configured assessment role
max_attempts = 3

[[objective]]
id = "project"
title = "Ship the product"
kind = "project"
deps = ["m1"]                      # a project gate waits for its milestones
spec = "SPEC.md"                   # its contents are part of the scope digest
acceptance = ["python3 -m app --end-to-end"]
role = "integrator"
```

Ticket progress is derived from done (accepted and integrated) work; it cannot
be faked by a status edit. An objective with `acceptance` is not met by its
ticket count: the controller creates one acceptance gate at the boundary, runs
the commands in a detached, optionally resource-bound window at the exact
integrated revision, and a temporary integrator assesses the product against
the SPEC. A rejection cancels the gate and proposes corrective work; the same
scope is not re-assessed until work or criteria change. `max_attempts` bounds
repeated failures of the *same* acceptance question (the current scope
digest): successful gates never consume the budget, and amended criteria are a
new question with a fresh budget. The scope digest includes the SPEC contents
and linked ticket contracts, so changing either invalidates prior acceptance.

Acceptance commands run verbatim and pass only on exit code 0. Assert that a
command must fail by wrapping it (for example
`python -m tool /missing/file; test $? -ne 0`); a bare failing-by-design
command dooms its own gate.

### laws/\*.md

Laws are versioned Markdown with front matter. Three kinds:

- `mechanical` — enforced by code (rule: `max_attempts`). Fails closed on an
  unknown rule.
- `judgment` — supplied to agent prompts; reviewers cite them.
- `authority` — mechanically enforced (rule: `spending_class`, which caps the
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

Required front matter: `id`, `revision`, `kind`. Mechanical laws instead set
`enforcement: max_attempts 3`.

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
| `codic boot --from SPEC.md [--plan PLAN.md] [--backend herdr] [--no-run]` | plan from spec, then run |
| `codic planner` | run the planning agent on the current spec, propose, exit |
| `codic plan --from SPEC.md [--apply]` | preview or apply planner proposals |
| `codic run` | foreground runner |
| `codic runner status\|stop` | background runner control |
| `codic start\|pause\|resume\|drain\|stop` | fleet admission |
| `codic status` / `codic board` / `codic events` | observe |
| `codic agents` / `codic watch <name>` | live agents and pane output |
| `codic ticket add\|show\|amend\|priority\|prioritize\|profile\|scope` | author and adjust work |
| `codic claim` / `codic submit` / `codic attempt-fail` | manual worker protocol |
| `codic launch clear <id>` / `codic attempts clear <id>` | re-enable dispatch for a launch-blocked (#140) or attempt-looped (#158) ticket |
| `codic verdict` / `codic approve` / `codic accept` | independent review, approval, gate decision |
| `codic resolve show\|claim\|submit\|escalate` | integration-conflict recovery protocol |
| `codic requeue\|hold\|resume\|cancel` | maintainer lifecycle |
| `codic objectives` / `codic decisions` / `codic decide <id>` | progress and stable human decisions |
| `codic blockers` | actionable human decisions (non-zero exit if any) |
| `codic resources` / `codic resource drain\|resume` | external resources |
| `codic law list\|apply\|history\|validate\|explain` | laws |
| `codic policy [show\|validate]` | authority and budget |
| `codic reconcile` | classify external sessions against the journal |
| `codic doctor` | one-shot recovery report |
| `codic migrate --from EXPORT [--apply]` | import a V1 ticket export |
| `codic migrate --legacy V1 [--apply] [--force]` | import a V1 `.codic` |

### Key flags

```
--codic PATH              (global) .codic root; default .codic
--op-id ID                (per mutation) idempotent intent id; reusing an id
                          retries the same intent without double-applying

codic run       --backend mock|herdr|none   --max-workers N   (3)
                --interval SECS             (1.0)             --max-ticks N (0 = until stopped)
                --lease-ttl SECS            (3600, last-resort fallback)
                --control FILE              (mock control file for tests)
                --cwd PATH                  (repo root override)

codic boot      --from SPEC.md              (repeatable)
                --plan PLAN.md              --backend ...     --no-run (plan only)

codic heartbeat <id> --worker W --epoch E [--lease-ttl SECS]
codic reconcile --backend ... [--now ISO-8601] [--lease-ttl SECS]
```

Every mutation command accepts `--op-id`. Ticket files a worker touches
outside the declared `--file` scope fail closed at merge.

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
                     ^                                          |
                     |            (target moved / gate fails)   v
                     +--- escalate (design defect) -- integration_conflict
                                     (resolve) --> review_ready
```

- A claim reserves a worker slot and pins the contract, model, lease epoch and
  resources.
- The implementer works in an isolated worktree on a `codic/<ticket>-e<epoch>`
  branch and leaves the tree as it is; the controller commits the clone and
  lands the `submit` with a content-addressed evidence digest.
- Review and approval happen through the exact `codic verdict|approve`
  command the prompt embeds, bound to the exact commit, contract and evidence.
  A changed contract or commit invalidates a stale verdict.
- Idle or exited agents are reconciled by lifecycle (one correction request,
  then a protocol fence); lease expiry is the fallback. A missing submission
  is never recorded as an engineering rejection.
- Before merge, the changed paths are checked against the ticket's declared
  `files`; a change outside scope fails closed.
- The controller constructs a tentative merge in an isolated clone of the
  actual target HEAD, runs `[integration].gates` against that merged tree, and
  publishes with a compare-and-swap only if gates pass and HEAD is unchanged.
- Merge is serialized per target branch and verified against real Git history
  before a ticket is marked done. Gate output is durable evidence on failure.
- An accepted implementation that conflicts with the moved target, or fails a
  gate, enters `integration_conflict`: the commit, review, and approval stay
  valid and no implementation attempt is charged. A resolver reconciles the
  actual conflicted merge in an isolated worktree (`codic resolve claim`),
  then `codic resolve submit` publishes the resolution for a fresh focused
  review and approval; `codic resolve escalate` returns it to implementation
  when the defect is real. Mechanical recovery is bounded separately from
  repair; exceeding the bound raises an `integration_unresolved` decision
  instead of looping. Pure infrastructure failures (the merge tool itself
  erroring) are retried operationally and never charged to the ticket.

An agent never reviews or approves its own work; the controller refuses it by
identity. When `strict_family_separation` is on, the reviewer and approver
model families must also differ, unless an explicit `[[pairings]]` rule decides
otherwise.

## Real agents and failure modes

Real execution is fail-closed. `codic run --backend herdr` and `codic boot`
refuse to start if any role model lacks `agent_model` or a launcher; they never
silently fall back to mock workers or a mock merge. The `mock` backend exists
for tests and offline demos only and must be selected explicitly.

The agent driver passes each role its skill (`codicil-v2/skills/<role>.md`)
and the applicable laws; the outcome reaches the journal only through the
validated submission command, never through chat output. Mechanical laws are
enforced by the controller, never by the model. Sessions the controller does
not own are never read, prompted, or closed.

## State layout

```
.codic/
  capacity.toml  policy.toml  objectives.toml
  laws/            versioned law documents
  contracts/       immutable ticket contracts
  state/
    events/        authoritative append-only journal (one JSON per seq)
    evidence/      content-addressed evidence
    intents/       external-action intents (recorded before the action)
    sessions/      Herdr name -> pane ownership records
    worktrees/     isolated per-ticket Git worktrees (gitignored with .codic)
    acceptance/    gate evidence scripts and reports
    merges/        tentative-merge state per target branch
    lifecycle/     agent idle windows and protocol-failure guards
    supervisors/   detached-job supervision
    tickets/       regenerated projections
    locks/         writer lock (advisory flock)
    BOARD.md       regenerated board
    runner.pid  runner.log  planner.pid  planner.log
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
