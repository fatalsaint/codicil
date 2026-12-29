# Codicil 3.0.0rc22

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc22`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc22`, release identity: tag `v3.0.0rc22` (annotated), source
  revision `ff92e39b9b2fd3821f31a87c0a7935d2f2eeaa56` on `main`
  (carrying fix commit `59f2a65bdc7687da943d5a07073d6106d10d7a7d`
  directly on the 3.0.0 stable merge).
- Immutable identities preserved: `v3.0.0`, `v3.0.0rc1` through
  `v3.0.0rc21`, `rc-3.0.0rc1`, `v0.9.0`, `v0.9.1`, and `v2-final` are
  unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0`:
  - #291 runner heartbeat stays fresh during synchronous gates.
    `Runner.run()` now starts a background heartbeat thread (5s
    cadence) that keeps the durable heartbeat record advancing while
    the main thread is blocked in a synchronous finalization gate
    (`finalize_implement` submission gates run subprocesses in-process
    for minutes). Submission gates now execute via `Popen` with a
    progress registry (`gate_progress_begin/end/snapshot` in
    `agent_worker`); timeout and exit-code semantics are unchanged.
  - #291 gate progress is observable. The heartbeat record carries
    the active gate (`cmd`, `pid`, `started_at`) when one runs, and
    `codic runner status` surfaces it as `gate` with `command`,
    `pid`, `elapsed_secs`, and `child_alive` (live pid check at read
    time). `responsive` remains the heartbeat-age check, now kept
    fresh by the thread, so a healthy long gate reads responsive
    with its progress shown instead of as a false unresponsive state.
    Status output gains the `gate` key (null when no gate runs);
    existing keys are unchanged.
- Platform neutrality: liveness and gate progress are generic process
  state. No project, provider, model, or device-type assumptions.
  All 3.0.0 behavior is otherwise unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc22`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc22-py3-none-any.whl` sha256
  `170d044d998e1d5aa453d8c3e1b306d7f1cf458d0aecf3fe479f7da7ba9e95f4`
- `codicil-3.0.0rc22.tar.gz` sha256
  `5eb1692a8b6e8408e050ece291101cfd860d97fb35e947f61c2ce148a40961bd`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc22
python3 -m venv .venv && . .venv/bin/activate
pip install build
python -m build --wheel --sdist
sha256sum dist/*
```

Toolchain of the recorded build: Python 3.14.10, `build` 1.6.1 (isolated
build environment). As with prior cuts, archives embed build timestamps, so
a fresh build can differ in these digests; they identify the recorded build,
not the source tree.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 116/116 green,
  including the new `tests/test_runner_heartbeat_gates_291.py`
  (blocking real gate child: heartbeat advances repeatedly during the
  gate, `runner status` reports responsive with gate command,
  elapsed, and child liveness until exit; registry roundtrip).
- Pre-fix, the new suite failed on 3.0.0 (no gate registry, heartbeat
  at frozen during the gate, no gate field in status).
- Existing decisions/notifications (M9), worker lifecycle (M1), idle
  collection (#208), corrective (#159), runner liveness (#283),
  incremental replay, and supervisor handoff (#248; one load-timing
  flake on first run, green on consecutive reruns) suites remain green.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0` (or any earlier tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc22-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick` (plus `gate` details while a long gate runs).

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.

## 6. Compatibility considerations

- Journal compatibility (3.0.0 → RC22): no new event types, no payload
  changes, no reducer changes. Heartbeat/gate records are state files,
  not journal records. Cumulative constraints from RC7-RC21 records
  apply unchanged.
- Semantics preserved: gate execution, timeouts, exit codes, tick
  sequencing, heartbeat staleness threshold (120s), and all 3.0.0
  guarantees are unchanged. `runner status` gains the additive `gate`
  key only.
- Python: same floor as 3.0.0 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is `v3.0.0` (`0f8a1ae`), installed the same way as §4.

- Direct rollback is supported: RC22 introduces no new event types or
  payload fields. A leftover `gate` field in the heartbeat file is
  ignored by 3.0.0's status reader.
- Known rollback regression: heartbeat again stalls during long
  synchronous gates and status again reports false unresponsive
  states (#291 returns). Prefer staying on RC22.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #291 is carried and closed at this cut. The upstream board has
no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC22 into a project, editing project capacity, policy, or
service configuration, validating project workloads, or observing
project fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
