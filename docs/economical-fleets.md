# Economical fleets

Codicil is built for financially sustainable long-running fleets. Production
experience: several continuously-running metered API agents burned a month of
budget in days. The burn is almost never the useful work; it is context
re-injection, idle polling, and sessions kept alive past their usefulness.
Codicil's mechanisms already bound most of it — this is how to configure them
and where the remaining waste lives.

No provider billing integration lives here on purpose: cost accounting is a
separate proposal. These are configuration and discipline, not a subsystem.

## What Codicil already bounds

- **Boot context is budgeted by law.** Law ≤ 2,048 tokens, Census ≤ 1,024,
  board ≤ 8,192, per-role skill files ≤ their declared budget (`check`
  enforces, I1). A boot manifest is pointers to state, not copies of history.
- **Sessions rotate.** Epoch expiry (age, wake count, superseded Law) ends
  sessions before they accumulate transcript weight; the successor boots
  from the manifest, not the memory (SPEC 6.9).
- **Waiting is free.** Detached jobs run outside sessions; an agent that
  must wait ends its turn (6.5). An in-session `sleep` loop on a metered
  subscription is the single most expensive habit a fleet can have.
- **Repeat spend is refused.** Burn budgets (6.13) stop a lineage from
  paying twice for the same investigation; the blocked-loop gate refuses a
  second session at an unchanged contract.
- **Idle capacity is surfaced, not polled.** The watchdog wakes a watcher
  once after `[watchdog].after_secs`; the board's liveness block names the
  blocker. Nothing needs a cron of `codic status`.

## Mixed-model fleets

Role aliases are the mechanism: cheap fast model for volume work, strong
model only where judgment is bought.

```toml
[llm]
model = "cheap-fast-model"          # fleet default

[agents.implementer]
count = 3
agent = "omp"
model = "cheap-fast-model"          # volume: contracts are complete,
                                    # judgment is in the ticket, not the model

[agents.reviewer]
count = 1
agent = "claude"
model = "strong-model"              # judgment: one verdict gates many
                                    # cheap sessions

[agents.architect]
count = 1
model = "strongest-model"           # rare: writes contracts, not code
```

The economics: a reviewer verdict costs one strong-model session; it gates
three cheap implementer sessions. Ratio the reviewer count down before you
ratio the model down — a missed defect costs a whole session to find later.

## Three deployment shapes

**Local-only** (subscription-funded or local models, $0 marginal):

```toml
[harness]
backend = "herdr"
[llm]
model = "local-model"
[epoch]
max_age_secs = 3600                 # rotation is free; rotate often,
                                    # stale context costs accuracy
```

**Hybrid** (local volume, metered judgment):

```toml
[agents.implementer]
model = "local-model"               # bulk work off the meter
[agents.reviewer]
model = "metered-strong"            # pay only for verdicts
[progress]
window_days = 30                    # local fleets move slower between
                                    # accepted revisions; keep the ask honest
```

**Cloud/metered** (everything metered — the discipline case):

```toml
[epoch]
max_age_secs = 900                  # short sessions; context weight is
max_wakes = 8                       # literally the bill
[watchdog]
after_secs = 1800                   # one wake per half-hour, not a poll loop
[agents.implementer]
count = 2                           # fewer parallel lanes than local:
                                    # parallel metered lanes multiply burn
[progress]
window_days = 7
```

## Resource-dependent inference blackouts

When inference itself depends on a resource the fleet holds (a GPU rig that
serves the model, a license seat), the resource window doubles as a cost
gate: admission is exclusive, so only one session can spend metered tokens
against the device at a time, and `codic window close` ends the spend.
Tickets declare `--resource rig-a`; `codic window open rig-a --ticket N`
admits; anything else about that ticket's device work is refused (I7). The
blackout is not a feature flag — it is what exclusivity costs, and the
marker records exactly who was admitted against which contract.

## The remaining waste is yours

Codicil bounds what agents read at boot and refuses repeat spend. It cannot
stop an orchestrator from dispatching work nobody asked for. The levers that
stay human: keep Law short (every token is per-boot, per-agent), write
complete contracts once instead of three wake-pinned corrections, and let
`codic check` stay green — a red check makes every agent re-derive what the
state should have said.

## Measured boot payloads

Measured on a fresh init (2026-12-01, `--backend none`): boot manifest
~750 tokens, STATE.md ~870, BOARD.md ~53. The manifest carries Law,
Objectives, and the board; Census lives in STATE.md, not the board, so
the manifest contains no duplicated block. Every mechanism that grows
these payloads is budget-enforced (I1: Law 2,048 / Census 1,024 / board
8,192), and the budgets are law, not config — an agent's per-boot read
cannot silently grow past the point where fleet count times tokens
becomes the bill.

The manifest is delivered once per boot/rotation, not per wake: an
epoch-managed wake is one line (6.5), and rotation replaces the payload
rather than appending to it. Repeated historical context injection has
no path in the mechanism: sessions boot from the manifest, and the
manifest is generated from current state, never from transcripts.
