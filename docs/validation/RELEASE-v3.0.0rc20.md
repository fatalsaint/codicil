# Codicil 3.0.0rc20

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc20`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc20`, release identity: tag `v3.0.0rc20` (annotated), source
  revision `7a87200ab15f910d9aceb84558cdbbde6e041832` on
  `phase5-policy-lifecycle` (carrying the independently reviewed prune
  commit `ceae2f85fc7c8d2fc48b3c856fe0a2a9cda21dfb` unchanged, plus the
  incremental replay follow-on below).
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6`, `v3.0.0rc7`, `v3.0.0rc8`,
  `v3.0.0rc9`, `v3.0.0rc10`, `v3.0.0rc11`, `v3.0.0rc12`, `v3.0.0rc13`,
  `v3.0.0rc14`, `v3.0.0rc15`, `v3.0.0rc16`, `v3.0.0rc17`, `v3.0.0rc18`,
  `v3.0.0rc19` are unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc19`:
  - Runner read prune (independently reviewed and passed at the design
    gate): when `capacity.notification_command` is empty,
    `Runner._sync_decisions` returns right after `blockers.sync`,
    skipping the notification-only tail that enumerated open decisions
    and reran per-project reports (full journal replays) just to call
    `_notify`, which already returned without effect when no hook is
    configured. Blocker compute, decision opening/resolution, the
    return value, admission, and all enabled-notification behavior
    (at-most-once decision/incident delivery, project completion) are
    unchanged. Matched alternating bench (5 runs/side, same fixture):
    `_sync_decisions` replays 4 → 2 per call; full tick 21.5 → 19.5
    replays. No whole-runner speed claim beyond those measured deltas.
- Explicitly not carried: the rejected generic snapshot designs
  (commits `eb7409f`, `d36d78b` on the preserved
  `feat/runner-read-snapshot` branch in its own worktree, with design
  evidence in `docs/design/runner-read-snapshot-efficiency.md`).
  `Controller.state()` validation, journal replay, scheduling, sleep
  timing, and transaction boundaries are byte-identical to RC19
  except the one guard above.
  - Incremental replay cache in `Controller.state()`: the raw
    reducer state is cached and advanced by applying only new events
    (`Journal.read_since` validates suffix continuity), returning deep
    copies with #290 reconstruction projected on the copy. Any
    non-append-only fingerprint change (count/max/total/mtime),
    corruption, or gap falls back to full validated replay;
    `_transact` always full-replays under the lock and invalidates on
    commit, and config reload invalidates. Normal mutable `State`
    semantics are preserved exactly (no wrappers); measured idle-tick
    full replays drop 19 → 1 at field event:tickets ratios, while a
    ticket-heavy stress fixture (8,000 tickets) is slower due to
    per-call deep copies — both recorded in §3.
- Platform neutrality: the guard reads only the generic notification
  configuration. No project, provider, model, or device-type
  assumptions. RC19 advisory scoping and all earlier guarantees are
  unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc20`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc20-py3-none-any.whl` sha256
  `30348fce9349c182a3a323bfdca711c1bb732a2c70f653c0108f199a9cc597b9`
- `codicil-3.0.0rc20.tar.gz` sha256
  `36b1e1a8fec6818fe13904ddb4c1f68f11c31ef3e11c49ad88867ca1339cba89`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc20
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
`3.0.0rc20`; console scripts run; source inspection confirmed the prune
guard and RC19-carried changes are present in the installed package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 115/115 green,
  including the extended `tests/test_m9_decisions.py` disabled-tail
  test (zero notification-tail replays, identical opened decisions)
  alongside the existing notification delivery tests.
- Independent gate reproduction before release: RED on RC19 with the
  exact candidate test bytes (`tail_replays=2`), GREEN on the prune
  commit (M9 + M0), plus separate base/candidate disabled-notification
  parity (same decision opened/resolved, same event types, no
  notification intents). Matched bench retained:
  `scripts/bench_runner_read_prune.py` (4 → 2 replays per
  `_sync_decisions` call; 21.5 → 19.5 per tick).
- Incremental replay evidence: `tests/test_incremental_replay.py`
  (prefix equivalence vs fresh replay, zero full replays on unchanged
  views, external-append advance, mutation isolation of returned
  views, transact invalidation, corrupt/gap fail-closed split,
  capacity-reload rebuild, #290 reconstruction preserved). Matched
  benches: prune fixture tick replays 21.5 → 19.5 from the prune
  alone; field-ratio fixture (400 tickets, ~4,900 events) idle tick
  3.2s/19 replays → 0.9s/1 replay with the cache; ticket-heavy stress
  fixture (8,000 tickets, 4,442 events) candidate is slower
  (9.2s vs 7.0s) because per-call deep copies dominate there. Both
  directions are recorded here; no field CPU claim is made from the
  stress fixture.
- Existing decisions/notifications (M9), milestone acceptance (M8),
  and all other suites remain green unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc19` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc20-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

Behavior notes on upgrade: none observable. Projects with a
notification hook configured get identical delivery behavior;
projects without one simply stop paying the pruned replays.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.

## 6. Compatibility considerations

- Journal compatibility (RC19 → RC20): no new event types, no payload
  changes, no reducer or `Controller.state()` changes. Journals replay
  identically in both directions subject to the cumulative
  constraints recorded for RC7-RC19.
- Semantics preserved: blocker compute/sync, decision journals,
  notification delivery when configured, admission, scheduling, and
  all RC7-RC19 guarantees are unchanged.
- Python: same floor as RC19 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc19` (`5892746`),
installed the same way as §4.

- Direct rollback is supported: RC20 introduces no new event types or
  payload fields.
- Known rollback regression: the disabled-notification tail replays
  again each tick (the prune this cut removes). Prefer staying on RC20.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. This cut carries the independently reviewed runner read-prune
increment (no upstream ticket number; maintainer-authorized direct
implementation for release). #270 through #290 remain closed. The
upstream board has no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC20 into a project, editing project capacity, policy, or
service configuration, validating project workloads, or observing
project fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
