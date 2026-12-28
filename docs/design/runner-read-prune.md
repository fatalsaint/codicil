# Runner read prune: skip the disabled-notification tail

Status: Stage 1 increment 2, local contract written before edits.
Base: frozen RC19 `e206f94`. This replaces the rejected snapshot
designs (`eb7409f`, `d36d78b`, evidence commit `b455e0b` in the
sibling worktree): no cache, no wrapper, no sequence guard, no
`Controller.state()` change.

## Premise (verified on base)

`Runner._sync_decisions` (`lib/codic_fleet/runner.py`) does two jobs:
blocker compute/sync, then a notification tail. When
`capacity.notification_command` is empty, `_notify` returns `False`
before doing anything (`runner.py:_notify` checks the command
first), so the entire tail is a no-op — but it still costs full
journal replays every tick:

- enumerating open decisions via a fresh `self.c.state()`,
- one `obj_mod.report(self.c.state(), declared)` per project
  objective,
- one more `self.c.state()` per met project gate.

On an idle tick those are pure waste: the same replays are counted
in the Stage 1 baseline (23 full replays/tick on an empty journal).

## Change (one guard, runner only)

In `_sync_decisions`, immediately after `opened = blockers.sync(...)`,
return `opened` when the notification command is empty, skipping
only the notification tail. Blocker compute, decision
opening/resolution, the return value, admission, and all
enabled-notification behavior are unchanged. `Controller.state()`,
`Journal`, `State`, transaction boundaries, resource/scheduling
code, and sleep timing are untouched.

## Acceptance checks

- RED on base: with notifications disabled, a project objective
  declared, and an open decision present, `_sync_decisions` performs
  notification-tail replays after sync (enumerate + report calls)
  while producing identical opened decisions.
- GREEN on candidate: zero replays after sync in the disabled case;
  opened/resolved decisions identical to base on the same fixture.
- Enabled path unchanged: `tests/test_m9_decisions.py` notification
  tests (at-most-once decision/incident delivery, project completion)
  stay green.
- Matched replay-count bench (`scripts/bench_runner_read_prune.py`,
  alternating base/candidate subprocesses): report the actual
  per-call replay and wall delta for the pruned tail and for a full
  tick; no CPU claim beyond the measured delta.

## Non-goals

No snapshot/cache/guard/helper refactor, no sleep or scheduling
change, no Herdr probe change, no incremental replay. Further safe
read batches, if any, are identified from measured call sites in a
later, separately reviewed increment.
