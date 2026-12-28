# Codicil 3.0.0rc9

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc9`. Release delivery ends here: deployment into
any project fleet, project configuration changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc9`, release identity: tag `v3.0.0rc9` (annotated), source
  revision `27ea481e7fa47ec180a95cf8fe0a84d79b474a13` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6`, `v3.0.0rc7`, `v3.0.0rc8` are
  unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc8`:
  - #280 cancelled linked tickets are retired from objective progress.
    `objectives._progress()` partitions linked tickets into live and
    cancelled: cancelled tickets are reported under a new derived
    `cancelled` key and excluded from `total`/`done`/`outstanding`/
    `remaining`/`all_done` accounting, so a superseded ticket cancelled
    by a maintainer no longer strands an objective at
    `blocked_reason="linked tickets are not done"` forever. Retired
    tickets stay in linked history and in the scope digest (their
    contracts still bind scope identity), so cancelling changes no
    digest and invalidates no accepted gate; live tickets block exactly
    as before.
  - #280 acceptance gates are claimable after retirement.
    `gate_candidate()` deps exclude cancelled linked tickets because
    `deps_done` requires status `done`; a gate depending on a cancelled
    ticket could never be claimed. Ordinary ticket dependencies are
    unchanged: work depending on a cancelled ticket still waits, by
    design, since only objective-derived gate deps are filtered.
  - #281 submission refuses while a window wait is pending.
    `ticket.submit` now refuses when the ticket holds a durable FIFO
    window-queue place for the current lease (session + epoch), with
    the acquire/cancel exits named, exactly as it already refused
    while a window is open. A queued assignment therefore cannot be
    converted into review-ready work without its required device
    evidence, and the place is never dropped silently by a submit.
  - #281 idle finalization defers behind the wait. `Runner` idle
    finalization for a worker pauses while `_window_wait_pending()`
    matches the current session/epoch, using the planned-outage
    pattern: the inactivity clock restarts when the wait ends,
    heartbeat renewal keeps the lease alive, and no nudge, submit, or
    fence fires while queued. Explicit exits are unchanged: acquire
    the window, `codic window cancel`, attempt-fail, or lease expiry
    (which drops the place through the existing lease-death purge).
- Platform neutrality: every mechanism reads only generic journal
  state (ticket status, objective linkage, window queue places, lease
  generations). No project, provider, model, or device-type
  assumptions. RC8 recovery/re-verification guarantees and RC7
  scheduling/fairness guarantees are unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc9`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc9-py3-none-any.whl` sha256
  `401fcb37fc674d227a7c64501e7cb9d44088a97091e6856a9395ddac2fe198d7`
- `codicil-3.0.0rc9.tar.gz` sha256
  `837a92de597fff9223b2825a9cfbb90046a80864d33e60ed8e41e48d7c63f4b0`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc9
python3 -m venv .venv && . .venv/bin/activate
pip install build
python -m build --wheel --sdist
sha256sum dist/*
```

Toolchain of the recorded build: Python 3.14.10, `build` 1.6.1 (isolated
build environment). As with prior cuts, archives embed build timestamps, so
a fresh build can differ in these digests; they identify the recorded build,
not the source tree.

Package verification performed on the installed wheel: version metadata
`3.0.0rc9`; console scripts run; source inspection confirmed the #280 and
#281 changes and the RC8-carried changes are present in the installed
package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 104/104 green,
  including the new
  `tests/test_cancelled_objective_and_window_wait_280_281.py` (6 tests:
  cancelled ticket retired from progress with scope-digest stability
  and restart equivalence, live ticket still blocks, gate candidate deps
  exclude cancelled and satisfy `deps_done`, cancelled-only objective
  completes vacuously, submit refused while a window wait is pending
  then lands after explicit window cancel with lease and queue intact
  through the refusal, idle finalize defers with lease/queue/session
  untouched while queued then proceeds after cancel).
- Pre-fix, the new suite failed 6/6 against `v3.0.0rc8`; the reporter's
  isolated reproduction script for #281 also reproduced verbatim on the
  RC8 tree (idle autosubmit fired, queue place dropped).
- Existing milestone/acceptance (#M8), fair-window (#277),
  resource-window (#267), window-drain (#276), gate/window (#272-#274),
  idle (#270/#208), and context-view suites remain green unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc8` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc9-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy.

Behavior notes on upgrade:

- Objectives with cancelled linked tickets report them under
  `cancelled` and unblock immediately on first `objectives` read; no
  operator action and no scope-digest change. An objective that was
  ready-but-ungated due to a cancelled ticket becomes gate-ready; the
  next gate candidate carries only live deps.
- Workers holding a pending window wait stop being auto-submitted on
  idle. An agent that intended to submit without running its required
  workload now receives a refusal naming the acquire/cancel exits.
  Assignments already submitted under RC8 in this state are unaffected
  (their history is journalled facts; remediation belongs to project
  operations).

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.

## 6. Compatibility considerations

- Journal compatibility (RC8 → RC9): no new event types and no payload
  changes. Both changes are live-derivation only: objective progress is
  a pure function of journalled ticket statuses, and the submit refusal
  reads existing `window_queue` ledger state. An RC8 journal replays
  under RC9 with identical ticket/resource state; only derived
  objective accounting changes (cancelled tickets move from
  `outstanding` to the new derived `cancelled` key). Scope digests are
  byte-identical for the same journal, so accepted gates stay accepted
  across the upgrade.
- Reverse direction (RC9 journal under the RC8 binary): event types and
  payloads are unchanged since RC7/RC8, so replay succeeds, with the
  cumulative constraints from the RC7/RC8 records (queue events block
  RC6-and-earlier; RC8 gen-round op scoping differs under RC7). Under
  RC8 the derived report simply lacks the `cancelled` key and counts
  cancelled tickets as outstanding again.
- Semantics preserved: live linked tickets, gates at a given scope,
  ordinary ticket dependencies, open-window submit refusal, and all
  RC7/RC8 scheduling, fairness, recovery, and fencing behavior are
  unchanged. A stale queue place bound to a superseded session/epoch
  does not block submit (the refusal matches the current lease only)
  and is dropped by the existing reconciler sweep.
- Python: same floor as RC8 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc8` (`b374416`),
installed the same way as §4.

- Direct rollback is supported: RC9 introduces no new event types or
  payload fields. The cumulative constraints from earlier records apply
  unchanged (against RC8 as target they are vacuous for RC9 journals).
- Known rollback regressions: cancelled tickets again count as
  outstanding in objective progress (#280 returns), and idle submission
  again fires behind a pending window wait (#281 returns). Prefer
  staying on RC9 if either condition is active.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #280 and #281 are carried and closed at this cut; #270 through
#279 remain closed. The upstream board has no other open issues at
tagging time.

## 9. Out of scope for this delivery

Deploying RC9 into a project, editing project capacity or policy files,
validating project workloads, or observing project fleet progress. Those
are the project operations owner's responsibilities and should be
coordinated separately.
