# Codicil operations

A runbook for running a Codicil fleet. Codicil is a single-writer, file-first,
database-free control plane: the event journal under `.codic/state/events` is
the only truth; `BOARD.md` and `state/tickets` are regenerated projections.

## Layout

```
<repo>/.codic/
  capacity.toml      worker pool, models, providers, resources, harness
  policy.toml        standing authority + monetary budget
  objectives.toml    objectives and the tickets that advance them
  laws/*.md          versioned laws (mechanical | judgment | authority)
  contracts/         immutable, content-addressed ticket contracts
  state/events/      the authoritative journal (append-only)
  state/evidence/    content-addressed evidence
  state/intents/     external-action intent recorded before the action
  state/BOARD.md     regenerated board (never edited)
```

`codic --codic <path>` selects the `.codic` root (default `./.codic`).

## Ticket lifecycle

`proposed → implementing → review_ready → approval_ready → merge_ready →
merging → done`. A rejection or failed merge returns the ticket to `proposed`
with a new lease epoch. Free-form status edits are refused; use the validated
transitions. Every mutation takes an `--op-id`; reusing an op-id retries the
same intent without double-applying.

```
codic ticket add 1 --title T --role implementer --question Q --accept A \
     --file src/a.py --blocked-by 0 --objective ship
codic ticket show 1 | codic board | codic status
codic claim --next --worker w1            # or: codic claim 1 --worker w1
codic submit 1 --worker w1 --epoch 1 --commit SHA --evidence EV
codic verdict 1 accept --reviewer r1 --commit SHA --model mr
codic approve 1 accept --approver a1 --commit SHA --model ma
codic requeue|hold|resume|cancel 1 --reason ...
codic ticket priority 1 100
codic ticket amend 1 --accept "new scope"   # invalidates bound verdicts
```

Run the fleet: `codic run --max-workers 3 --interval 1.0`. The runner is a
foreground loop, not a daemon; stop it any time. Restart reconciles from the
journal and never double-launches or leaks capacity.

## Laws, policy, authority, budget

Laws are versioned files. Mechanical laws are enforced by code and fail closed
on an unknown rule; no LLM interprets them. `max_attempts` bounds unsuccessful
repairs (a failed attempt, a rejected review/approval, a failed merge), not
lifetime dispatches.

```
codic law list | codic law apply --op-id L1 | codic law history
```

`policy.toml` holds standing grants (default deny):

```toml
[authority]
spend_classes = ["prepaid"]     # metered classes runnable without asking
[amendment]
auto = "in_scope"               # none | in_scope | all
scope_files = ["src/*"]
[budget]
metered = "allow"               # deny | allow standing metered spend
cap_claims = 10                 # 0 = uncapped; else max concurrent metered claims
```

A metered model needs its cost class granted AND the metered budget enabled;
`cost = "unknown"` is never treated as free. Concurrency, provider quota and
the monetary budget are separate limits. `codic policy` shows the loaded policy.

## Objectives and planning

Objective progress is derived from done (accepted+integrated) tickets, so it is
idempotent. Stagnation fires when an objective is unmet with no active or
eligible work.

```
codic objectives
codic plan status          # exhausted? needs_planning? last signature
codic plan apply --file proposals.json   # planner/architect proposal
codic plan trigger --op-id P1            # acknowledge an exhausted state (loop guard)
```

A proposal (`{"add":[...], "amend":[...]}`) is validated for dependency
existence, acyclicity and write-scope conflicts. A maintainer may propose
anything; a planner is auto-accepted only within standing amendment authority,
else the out-of-scope items are refused for a maintainer. Planning is triggered
only on genuine exhaustion (no claimable and no active work) and only once per
distinct state.

## Resources

Generic external resources (a GPU, a service, a device) are managed by Codicil,
not by agent scripts. Configure them under `[resources.<name>]` with
`exclusive`/`capacity`, optional `depends_on`, `recovery_deadline_secs`, and
`hooks` (`pre_exec`, `restore`, `health`). A resource releases only after
verified restoration; a failed hook or an expired recovery deadline quarantines
it. Unrelated work keeps scheduling.

```
codic resources
codic resource drain gpu0 --op-id D1     # suspend admission
codic resource resume gpu0 --op-id R1    # lift a drain or clear a quarantine
```

## Recovery and blockers

`codic doctor` reconciles leases and reports projection drift plus a recovery
picture: blockers, objectives, `needs_planning`, and quarantined resources.

```
codic doctor
codic blockers        # specific, deduplicated asks that need a maintainer
```

Blockers are only things the fleet cannot resolve itself: a quarantine, an
exhausted repair budget, work with no authorized model, a quarantined resource,
a stagnant objective, or genuine exhaustion. Ordinary waits are not blockers.

## Migration (V1 → V2)

Migration is explicit and reversible; it never imports live V1 state and never
writes the journal until you apply. Keep your own V1 backup.

```
codic migrate --from v1-export.json          # dry run: report + proposed adds
codic migrate --from v1-export.json --apply  # import as a maintainer proposal
```

Finished V1 work is skipped (V2 needs real evidence for `done`); dependencies on
already-done V1 work are dropped as satisfied; dangling deps are reported.
Re-running finds nothing new to import. To reverse an import, cancel the
imported tickets.

## Backends

`[harness] backend = "mock" | "herdr"`. Mock runs workers as real subprocesses
(the deterministic tests). Herdr runs each worker as a real process in an
explicit pane inside a dedicated Codicil workspace, never the focused pane:

```toml
[harness]
backend = "herdr"
herdr_session = "codic"     # a named session; never the operator's default
workspace = "codic"
```

Demonstrations: `python3 scripts/demo_herdr.py <session>` (real Herdr panes on a
disposable git project) and `python3 scripts/demo_pilot.py` (deterministic
end-to-end exercising the operator surface).
