# Configuration reference

Start with the [quick start](quickstart.md) to set up a project. Use this page
to look up options in the files under `.codic/`. Run `codic --help` or
`codic <command> --help` for command syntax.

`codic init` writes starter configuration files under `.codic/`. Start with
the commented examples and change one setting at a time. Codicil rejects
unknown model, provider, and profile references, invalid enum values, and
negative bounds instead of choosing defaults for them.

## `capacity.toml`

Pool, models, providers, roles, external resources, integration, harness and
launchers.

#### `[pool]`

| Key | Type | Default | Meaning |
|---|---|---|---|
| `global` | int | unset = unlimited | Concurrent worker slots. Active leases in the journal determine how many are in use. |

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

Configure roles for implementation, review, approval, and integration under
`implementer`, `reviewer`, `approver`, and `integrator`. The optional `architect`
role helps scope tickets before implementation. See the
[operator reference](../codicil-v2/OPERATIONS.md#ticket-lifecycle) for details.
The planner uses the `planner`, `architect`, or `implementer` model configuration.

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
| `window_scoped` | bool | `false` | A `requires_device` claim does not reserve this resource for the whole assignment; the worker acquires it per workload with `codic window`. See [Execution-scoped resource windows](#execution-scoped-resource-windows). |
| `window_wait_timeout_secs` | int | `3600` | Default bound a `codic window open` waits for the lane to become ready. |
| `window_max_hold_secs` | int | `0` | Ceiling on one window hold; `0` means unlimited. A hold past the ceiling is force-closed and drained by reconciliation. This is a wedge guard, not an engineering budget. |
| `window_fairness_secs` | int | `900` | Provider-recovery gap after a window closes: while assessment work displaced by the lane's drains is pending, the next window open is refused for this long (dependent holders extend it by running). Also the cooperative-yield advisory horizon. `0` disables fairness gating and yield advisories. |

##### Execution-scoped resource windows

Two acquisition models coexist. Assignment-scoped (the default, `window_scoped = false`)
reserves the resource with the claim and holds it until the ticket leaves
`implementing`: correct for a worker that needs the device for its whole
assignment, and it serializes every device-flagged ticket when the resource is
exclusive.

Execution-scoped acquisition (`window_scoped = true`) is for concurrent
engineering on a scarce exclusive device: agents claim and do investigation,
implementation and CPU-side testing without the device, then take it for one
bounded workload at a time. Only the lane's exclusivity serializes the actual
device work.

```toml
[harness]
device_resource = "dev0"

[resources.dev0]
exclusive = true
window_scoped = true
recovery_deadline_secs = 300
```

The worker acquires and releases with its own lease identity, so the fence
authenticates every call. A superseded attempt can neither acquire the lane nor
release the current holder's window.

```bash
codic window open T42 --resource dev0 --worker "$CODIC_WORKER" \
      --epoch "$CODIC_EPOCH" --wait 3600     # blocks until the lane is ready
codic window status T42                      # what this ticket holds and since when
# ... run the device workload ...
codic window close T42 --resource dev0 --worker "$CODIC_WORKER" --epoch "$CODIC_EPOCH"
```

`open` waits (bounded by `--wait`, default 3600s, or `window_wait_timeout_secs`)
for another holder to release and for the pre-exec hooks to finish, then returns
with the lane `ready`. `--wait 0` reserves and returns immediately. A ticket may
hold at most one window per resource and may open and close it as often as its
assignment needs.

Waiting is fair and durable (#277). `open --wait` first takes a journalled
FIFO place in the lane's queue (bound to the caller's lease generation), and
only the head of the queue may acquire; poll timing never decides priority.
Places survive runner restarts and die with their lease (attempt fail,
expiry, quarantine, cancel, or submission); reconciliation drops abandoned
places whose session or epoch no longer matches. `codic window cancel`
surrenders a place voluntarily, and `codic window status` shows holders and
the queue. After a window closes on a lane with declared `drains`, the next
open is refused for up to `window_fairness_secs` while assessment work that
was displaced by those drains is still pending, so back-to-back windows
cannot starve provider-dependent reviews, approvals, and integration; work
with an alternative provider route, and work that itself needs the lane,
does not count as displaced, and at the cap the lane proceeds so device
work cannot starve either. A holder still running past the fairness horizon
with displaced backlog waiting receives one cooperative yield advisory (a
visible decision plus a prompt to its session): close at the next safe
workload boundary and reacquire afterwards. Yielding is advisory only,
never a forced preemption; the limits are that a holder which cannot safely
yield keeps the lane until its phase ends or the safety expiry
(`window_max_hold_secs`, lease fencing) intervenes, and already-running
dependent agents are paused by the window's pre-exec hook as a planned
outage rather than blocked at admission (new launches are refused or
deferred until the provider is usable again).

Submission is refused while a window is open: the workload is still running, so
its evidence is incomplete and releasing the assignment would race the restore
hooks. Close the window first. Submission is likewise refused while the
ticket holds a pending durable window wait for its current lease: the
required workload has not run yet, and submitting would silently drop the
queue place with the lease. Acquire the window, or cancel the wait with
`codic window cancel`, before submitting. Idle auto-submission pauses
while the wait is pending (the lease renews meanwhile) instead of
converting the wait into a submission.

If the runner process is suspected dead while a wait is pending, do not
cancel the wait or fail the attempt. Keep the lease alive yourself with
`codic heartbeat <ticket> --worker <worker> --epoch <epoch>` (your queue
place survives while the lease is alive and is purged only when the
lease ends), check `codic runner status`, and report the suspected
outage with `codic escalate <ticket> --worker <w> --epoch <n> --reason
"..."`, which opens a visible infrastructure decision for Operations
without touching your lease or wait. Re-running `window open --wait`
reattaches to the same durable place; duplicate waiter processes for
one lease collapse to that single place. An agent that ended its turn
while queued is prompted once when it reaches the head and the lane is
free (#284). Verified restoration (`resource.free`) retires any window
records still listed on the lane (#289) but keeps their marked drains
drained and listed until the owner's reopen+close lifts them through
the normal deferred path, or a maintainer resumes the drain target
(#290). Replay reconstructs automatic drains for any still-open
window from declared lane drains, so upgrading a journal whose open
events omitted `drains` (providers already drained at open time)
never drops drain protection for an active window. Until the lane
reconciles, other tickets are refused under an orphan record, while
the orphaned ticket itself may resume its record on the same lease
through the normal queue. The window drain gate excludes holdings of the opener
ticket and of tickets queued for that lane (#284): those agents are
already parked behind their windows, so counting them would deadlock
the launch behind its own waiters. Non-queued holders still gate
launch exactly as before. The gate applies to every window launch
path (#285): claim-time and acceptance supervisors, and execution-
scoped worker windows, whose pre-exec launch waits behind the same
`drains_clear` check instead of stopping the drained service under
unrelated active holders. A non-queued holder that has completed its
turn finalizes despite the outage after a bounded pause
(max(idle+correction grace, lease_ttl/3), #286) and releases its
holders, so the gate cannot deadlock behind a completed worker; a
holder frozen by its own open window is not outage-paused, but its
finalization defers while that window is in its active phase (#287):
a submit refusal because the window is still open defers instead of
attempt-failing, so no duplicate attempt starts beside a live device
workload. The runner prompts such a holder once per window to close
it when the workload is done.

When the lane is window-scoped, the runner injects this acquire/hold/release
protocol into every device-obligated native implementer prompt automatically
(naming the configured lane and the ticket's own lease identity). Projects may
add methodology on top in their own agent instructions, but the safety floor
needs no project text to be present.

Restoration follows the ordinary release path: a resource with `restore` or
`health` hooks drains and frees only after verified restoration, so the next
holder never gets a dirty device. Failed restoration quarantines the resource
and the runner re-verifies it on a bounded backoff. Every re-verification
round is a fresh journalled round, so repeated failures keep re-quarantining
instead of wedging in the draining phase, and the quarantine decision stays
open until a verified restoration frees the lane. `codic resource resume`
on a quarantined or still-unverified resource starts a verified
restore/health round (or reports the round already running); it never
clears the fence on ledger state alone.

The lane's declared `drains` apply to execution-scoped windows too: opening
the window marks those services drained in the same journalled event (except
any drain already in force), so model selection and admission refuse new
work that depends on them for the whole window. Closing the window lifts only
the drains the window marked, after verified restoration when the lane needs
it; a manual `codic resource drain` is never claimed or cleared by a window,
whether it predates the window or is added while it is open.

Reconciliation owns the durable cleanup, so a window never leaks the lane. It
force-closes a window whose ticket stopped implementing, whose lease was
superseded or quarantined, or whose hold passed `window_max_hold_secs`. A runner
restart does not disturb a live window: the reservation is journal state.

##### Hook inputs and the authenticated handoff

The supervisor signs the holder ticket's state for pre-exec hooks and window
workloads. Use the supplied epoch instead of guessing one or reading a mirror.
For acceptance windows that hold multiple resources, the payload names the
configured device lane if held, or the first resource in sorted order.

| Variable | Content |
|---|---|
| `CODIC_HANDOFF` | base64 canonical-JSON payload: ticket, epoch, resource, issuer, issued_at, ticket_quarantined, resource_phase, drained, drain_by, drain_reason |
| `CODIC_HANDOFF_SIG` | HMAC-SHA256 of the payload, keyed with the controller's `state/handoff.key` (0600, created on first use) |
| `CODIC_TICKET` / `CODIC_EPOCH` / `CODIC_RESOURCE` / `CODIC_ISSUER` | the same fields plainly (`CODIC_ISSUER` is `supervisor:runner`) |
| `CODIC_QUARANTINE` | JSON: ticket quarantine, resource phase, drained, drain metadata at issue time |

Verify the handoff against the controller's state before using its fields:

```
codic handoff verify "$CODIC_HANDOFF" --sig "$CODIC_HANDOFF_SIG"   # 0 = ok; 1 = refused
```

The JSON reply explains a refusal. For example, `signature` means the
signature didn't match, `stale-epoch` means the ticket has moved to a later
lease epoch, and `quarantine-drift` means the ticket's quarantine state
changed. Verification does not grant admission to a device.

For an admission decision, query the ledger separately. Exit `2` means Codicil
could not answer. Keep the device fenced rather than assuming it is safe:

```
codic query admission dev0 --admit    # 0 admit, 1 deny (drained/fenced), 2 unknown
```

Restore and health checks must still run without a handoff. The
[deployment guide](../deploy/README.md) explains how to keep journal access
private while allowing read-only queries.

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
| `lease_ttl_secs` | int | `3600` | Attempt lease length. The runner renews it every third of the TTL while a session is proven alive and in flight (`ticket.heartbeat` events, windowed and deduplicated), so long gate sequences keep their lease; headless workers renew from their own thread. A settled idle/done session with no pending window wait stops renewing (#286), and its planned-outage idle pause is bounded (see windows), so a completed worker cannot hold its claim resources behind a drain gate forever. Expiry is reserved for dead harnesses. |
| `abort_command` | string | `""` | Server-side session stop, run whenever a session is terminated or retired (it receives the session name in `CODIC_ABORT_SESSION`). Closing a pane does not stop a server-hosted agent; projects hosting sessions server-side must set the command that actually stops them. |
| `model_settle_secs` | float | `3.0` | Wait after `interactive_ready` before the first prompt to an OpenCode session (#293), so per-directory config/model/agent state has applied server-side before the session binds a model. Applies once per session (first prompt only); `0` disables. |

Runner liveness is durable and observable from every launch mode
(`boot`, foreground `run`, direct `codic-fleet run`): the runner writes
its pid to `.codic/state/runner.pid` and a heartbeat
(`{pid, at, log}`) to `.codic/state/lifecycle/runner-heartbeat.json` on
every tick. `codic runner status` reports `running` (pid exists),
`responsive` (heartbeat age ≤ 120s), `last_tick`, and the actual log
path (the heartbeat records where stdout points, so a direct launch's
redirect target is named, not just `boot`'s default). `pid: null` with
no heartbeat means no runner has registered. Codicil does not
auto-restart a dead runner: run it under your service supervisor
(systemd, supervisord, or equivalent) with restart-on-failure, or
restart it manually; worker leases and window queue places survive a
restart while workers heartbeat or their sessions stay live.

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
| `variant_probe` | command template | unset | Verify the effective model of a live session (issue #160, #292). Placeholders `{name} {cwd} {repo} {model} {requested}`; the command prints the variant the agent actually recorded, or nothing/`unknown` while no assistant message exists. One verdict per session; a mismatch journals `model.degraded`, surfaced in `codic status` and `codic agents`. Best-effort for variants: five misses and the probe is dropped. If the probe prints a full `provider/model` (optionally `#variant`) naming a different model than assigned, the session is stopped and the attempt fenced as a protocol failure — a wrong-model session never continues on a corrective turn (#292). |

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

## `policy.toml`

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

## Preconditions and policy packs

`codic init` writes `[preconditions] mode = "declared"`. In declared mode a
ticket's gates are whatever `[[preconditions.rule]]` entries you declare. With
no rules a ticket moves `proposed -> active -> done` with no qualification,
review, approval, integration, or scope requirement. That is the generic
default; it is not a missing configuration. Qualification is retired
methodology in declared mode end to end (#288): claim admits without it, the
dispatch blockers ignore it, and `claim --next` does not filter on it. Manual
`ticket qualify` remains available as an advisory record.

Selected tickets may additionally opt into automatic advisory architect
scoping without restoring any gate:

```toml
[advisory_scope]
tickets = ["STATE-1"]
```

In declared mode the scheduler then runs at most one automatic advisory
attempt per opted-in ticket and contract digest, held tickets included
(advice before implementation is a separate explicit `codic hold`, never an
effect of opting in). Attempt consumption and maintainer retry authorization
(`codic attempts clear`) are journal-projected per ticket and full digest, so
the bound survives ticks, restarts, failed launches, and digest round trips;
a fresh verdict settles the attempt by its exact qualify op id. Outcomes are
advisory only: claims stay independent of them. In v2-compat the list is
ignored and enforced qualification governs exactly as before.

To reproduce the V2 pipeline (qualification on claim, independent review and
approval, a passed scope check, and integration to the target branch) either
set `mode = "v2-compat"` (the compatibility profile, not the default) or copy
a policy pack: `packs/ninox/policy.toml` and `packs/ninox/capacity.toml`
declare exactly those gates as rules. A pack is data, not code; nothing in the
kernel changes.

Each rule names a `transition` and a `predicate` plus typed args. Rules on the
same transition are a conjunction (all must hold); there is no `or`/`not`.
Unknown predicates or args are rejected at policy load, not at evaluation.

`transition` is one of: `claim`, `submit`, `review`, `approve`, `done`.

`bound` selects how tightly a recorded fact must match the ticket's current
state to count:

| `bound` | A fact counts only when it matches |
|---|---|
| `current_revision` | the ticket's current commit |
| `current_contract` | the current contract digest (an amendment re-opens the gate) |
| `current_evidence_pair` | the current commit and evidence digest pair (fresh evidence re-reviews) |
| `any` | the fact exists at all (rare; for facts like "a decision was made") |

The predicate allowlist:

| Predicate | Args | Demands |
|---|---|---|
| `verdict_recorded` | `kind`, `decision`, `bound`, `independent?` | a verdict fact of `kind`/`decision`, bound per `bound`; `independent = true` requires the recorder's identity to differ from the implementer's (separation of duty) |
| `attestation_recorded` | `attestation_kind`, `subject`, `bound` | an authorized, correctly bound attestation fact; this is how externally verified properties (for example model-family independence, produced by Fleet) enter Core |
| `qualification_recorded` | `outcomes` (list), `bound` | a qualification fact with one of `outcomes` |
| `integration_recorded` | `target` | an integration fact for `target`; facts bound to a superseded target commit are refused |
| `check_passed` | `name`, `bound` | a recorded check named `name` = pass |
| `scope_check_passed` | `bound` | a passed changed-path scope check |
| `evidence_bound` | `digest` | evidence containing `digest` |
| `no_open_question` | `blocking_only?` | no open knowledge question |
| `checkpoint_present` | `within_attempt?` | a checkpoint exists |

Example: require an independent review and an approval before a ticket can
complete, both bound to the current revision:

```toml
[preconditions]
mode = "declared"

[[preconditions.rule]]
transition = "done"
predicate = "verdict_recorded"
kind = "review"
decision = "accept"
bound = "current_revision"
independent = true

[[preconditions.rule]]
transition = "done"
predicate = "verdict_recorded"
kind = "approval"
decision = "accept"
bound = "current_revision"
independent = true
```

Facts are recorded with `codic fact verdict`, `codic fact integration`,
`codic fact scope-check`, `codic fact attestation`, `codic fact check`, and
`codic ticket qualify`. A fact pins the binding tuple at record time;
eligibility is computed at evaluation, so a stale-bound fact stays in the
journal but stops counting, and a refusal names how many facts it refused as
stale-bound. See [revision binding](design/revision-binding.md).

## `objectives.toml`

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

Codicil counts a ticket toward an objective once it accepts and integrates
the work. When a plan applies planned objectives (`plan --from --apply`,
`boot`), every declared ticket id is validated against the journal and
the proposal's own adds before `objectives.toml` is written; an unknown
id fails the application naming the objective and the id(s), so a typo
cannot persist as a permanent `missing` entry. Hand-written
`objectives.toml` is not checked at load: declaring a ticket before it
exists remains allowed and reports as `missing` until it is created. A
cancelled linked ticket is retired: it is reported under
`cancelled`, excluded from outstanding/remaining/all_done accounting and
from acceptance-gate dependencies, and kept in the scope digest, so
superseding work by cancelling a ticket never strands the objective.
If you configure objective acceptance commands, Codicil runs them
at the integrated revision after the linked work is done. An integrator
assesses the result against the specification.

An acceptance command must exit `0` to pass. If you are testing that a
command rejects an invalid input, wrap it in a check for the specific exit
code you expect. `max_attempts` bounds repeated failures against the same
scope. Changing the linked contracts or the specification changes that
scope and invalidates prior acceptance.

## Laws in `laws/*.md`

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
