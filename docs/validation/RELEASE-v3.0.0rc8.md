# Codicil 3.0.0rc8

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc8`. Release delivery ends here: deployment into
any project fleet, project configuration changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc8`, release identity: tag `v3.0.0rc8` (annotated), source
  revision `b374416d9da7bd39ae72cd937d6c7558dcc0261f` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6`, `v3.0.0rc7` are unchanged and were
  not moved or re-tagged.
- Carries on top of `v3.0.0rc7`:
  - #278 live integration resolvers are recognized throughout
    reconciliation. The reconciler now has a busy classification for
    `kind == "recover"` sessions whose ticket is in
    `integration_conflict`, unheld, unquarantined, and whose resolver name
    and resolve epoch match the journal claim, mirroring the existing
    scope/implementing branches. Previously a live resolver fell into the
    generic stale sweep and was pane-closed plus `worker.end`-ed every
    tick; pane close does not stop a server-hosted agent, so the survivor
    kept working while a duplicate resolver was dispatched against it.
  - #278 duplicate dispatch is structurally blocked. `Runner._recover`
    no longer treats pane liveness as proof a server-hosted session is
    gone: a recover reservation plus an intent for the current claim
    epoch blocks re-dispatch until the reconciler's two-observation
    dead-session sweep confirms the loss and releases the slot. The
    #215 between-events leak (reservation with no intent) keeps its
    existing release path.
  - #278 stale and settled resolvers get the full stop. A recover session
    whose claim was superseded, whose ticket was held or quarantined, or
    which settled after resolution is terminated through the pane AND
    the project's `[harness] abort_command` hook (the #263 mechanism),
    including in the settled-pane sweep, which previously closed the
    pane only.
  - #279 failed resource re-verification no longer wedges a lane.
    `resource.verify` and `resource.recover` now bump the ledger gen
    round counter, exactly like acquire/restore (#210). Previously the
    reconciler's gen-scoped quarantine op id deduped every failed round
    after the first against it, no event moved the phase out of
    `draining`, and the failed supervisor stayed attached forever. Each
    failed round now journals a fresh quarantine, returns the resource
    to `quarantined`, and the bounded #266 backoff schedule applies.
  - #279 quarantine decisions clear only on verified restoration. The
    blockers condition persists while a verify/recover round is in
    flight (`draining` + verify), so `blockers.sync` cannot auto-resolve
    it as "condition cleared" mid-verification; the reconciler's
    `resource-quarantine:<name>` note is resolved only by a verified
    `resource.free`, and its open is generation-scoped so a later
    incident reopens visibly instead of deduping against the first.
    The failed supervisor result is cleared after quarantine so no pass
    re-reads it as fresh evidence.
  - #279 the supported recovery command verifies. `codic resource
    resume` on a quarantined resource keeps its existing verified
    restore/health round. On a `draining` unverified resource it starts
    a fresh verified recovery round under a new supervisor session when
    the previous one failed or died, and reports "already running"
    while a verification round is live. It never clears fencing or the
    quarantine decision on ledger state alone.
- Platform neutrality: every mechanism reads only generic journal and
  ledger state (intent kinds, resolver claims, resource phases, gen
  rounds, supervisor results). No project, provider, model, or
  device-type assumptions. RC7 scheduling and fairness guarantees
  (durable FIFO window queue, provider-recovery gap, cooperative yield,
  launch drain re-checks, assessment-first order) are unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc8`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc8-py3-none-any.whl` sha256
  `b9a47e9cd5a98b60c4b60721dd8126e5434e52839e2a539f49c1e2408d4a831c`
- `codicil-3.0.0rc8.tar.gz` sha256
  `a2ab2a6b4720de53ae9a4a17ad302fc8c025946b1834238be531ece5dace3c86`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc8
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
`3.0.0rc8`; console scripts run; source inspection confirmed the #278 and
#279 changes and the RC7-carried changes are present in the installed
package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 103/103 green,
  including the new
  `tests/test_recovery_and_reverify_278_279.py` (10 tests: live resolver
  busy across ticks with no pane close and no abort firing, live resolver
  across a full runner restart, no duplicate dispatch, superseded
  resolver terminated pane + abort hook, settled resolver pane-closed
  with abort hook, unconfirmed-dead resolver blocks re-dispatch until
  the sweep releases it and exactly one re-dispatch follows, second and
  third failed verification rounds re-quarantine with advancing gen,
  quarantine decision open through failed rounds and cleared only by
  verified free, `resource resume` runs verified recovery from a
  draining failed-supervisor state, resume while a verification runs
  reports in-progress without touching the fence, failed verification
  reconciles correctly across a runner restart).
- Pre-fix, the new suite failed 8 of 10 tests against `v3.0.0rc7`,
  reproducing both reported defects (live resolver in
  `stale_terminated` every tick; second failed verify stuck in
  `draining`; decision auto-cleared mid-verification; resume a no-op
  success over an unverified lane).
- Existing integration-recovery, resolution-slot, quarantine-reverify
  (#266), session-abort (#263), gate/window (#272-#274), resource-window
  (#267), window-drain (#276), and fair-window (#277) suites remain green
  unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc7` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc8-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy.

Behavior notes on upgrade:

- A lane currently wedged in `draining` with a failed verify supervisor
  attached (the #279 state) recovers through the supported command:
  `codic resource resume <name>` starts a fresh verified recovery round;
  on success the lane frees, on failure it returns to `quarantined`
  where the automatic backoff and the open decision take over. No manual
  journal surgery is needed.
- Live integration resolvers stop being terminated each tick; recovery
  dispatch additionally waits for sweep confirmation after a resolver
  death, which can add at most the sweep's confirmation tick before a
  replacement dispatch.
- The `resource-quarantine:<name>` note decision now resolves itself on
  verified restoration; notes opened by RC7 that are still open resolve
  on the next verified free of that resource.

## 5. Configuration requirements

No new required keys, no changed defaults.

| Key | Role in this cut |
|---|---|
| `[harness] abort_command` | Unchanged key, now documented in `docs/configuration.md`: the server-side session stop run on every session termination/retirement. Projects hosting agents server-side need it set for stale-session stops to reach the real session (#278 termination path). |

All other keys keep their RC7 semantics.

## 6. Compatibility considerations

- Journal compatibility (RC7 → RC8): no new event types and no payload
  changes. The only reducer change is derived state: `resource.verify`
  and `resource.recover` now advance the ledger `gen` round counter on
  replay. Phases, holders, and every other replayed field are identical;
  gen is used only to scope live op ids. An RC7 journal replays under
  RC8 with identical visible state.
- Reverse direction (RC8 journal under the RC7 binary): event types and
  payloads are unchanged since RC7, so replay succeeds. The RC7 binary
  derives lower gen values (it does not bump on verify/recover), so its
  own live quarantine op ids can dedup against journalled ones - that is
  the original #279 defect, which rollback reintroduces for lanes that
  need repeated re-verification. Cumulative RC7 constraints still apply
  on top: an RC7+ journal containing `window.enqueue`/`window.dequeue`
  events cannot replay on RC6 (see the RC7 record §6).
- Semantics preserved: lanes without restore/health hooks, projects
  without an abort hook, and all RC7 scheduling/fairness behavior are
  unchanged. The abort hook remains best-effort; where it is unset, a
  stale server-hosted session can still outlive its pane (documented
  limit, now stated in `docs/configuration.md`), but legitimate live
  resolvers are no longer terminated in the first place.
- Python: same floor as RC7 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc7` (`52abe19`),
installed the same way as §4.

- Direct rollback is supported: RC8 introduces no new event types or
  payload fields, so an RC8 journal replays under RC7 (with the gen
  caveat in §6). The cumulative RC7-era constraint is unchanged:
  confirm the journal contains no events the target cannot replay.
  Against RC7 as the target that check is vacuous; against RC6 or
  earlier, run the queue-event check from the RC7 record §7 first.
- Known rollback regression: on RC7 the #279 wedge returns for lanes
  whose verification fails repeatedly, and live recover resolvers are
  again terminated each tick (#278). If either condition is active,
  prefer staying on RC8.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #278 and #279 are carried and closed at this cut; #270 through
#277 remain closed. The upstream board has no other open issues at
tagging time.

## 9. Out of scope for this delivery

Deploying RC8 into a project, editing project capacity or policy files,
validating project workloads, or observing project fleet progress. Those
are the project operations owner's responsibilities and should be
coordinated separately.
