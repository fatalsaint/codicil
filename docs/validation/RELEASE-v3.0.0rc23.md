# Codicil 3.0.0rc23

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc23`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc23`, release identity: tag `v3.0.0rc23` (annotated), source
  revision `a3729001afab9c5f0ef781806ae48fe89858a307` on `main`
  (carrying fix commits `59f2a65` and `71ec47a` on top of the published
  RC22 line; RC22 itself remains published and unchanged).
- Immutable identities preserved: `v3.0.0`, `v3.0.0rc1` through
  `v3.0.0rc22`, `rc-3.0.0rc1`, `v0.9.0`, `v0.9.1`, and `v2-final` are
  unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc22`:
  - #291 runner heartbeat stays fresh during synchronous gates.
    `Runner.run()` starts a background heartbeat thread (5s cadence)
    that keeps the durable heartbeat record advancing while the main
    thread is blocked in a synchronous finalization gate
    (`finalize_implement` submission gates run subprocesses in-process
    for minutes). Submission gates now execute via `Popen` with a
    progress registry (`gate_progress_begin/end/snapshot` in
    `agent_worker`); timeout and exit-code semantics are unchanged.
    The heartbeat record carries the active gate (`cmd`, `pid`,
    `started_at`) when one runs.
  - #291 gate progress is observable. `codic runner status` surfaces
    the heartbeat's gate as `gate` with `command`, `pid`,
    `elapsed_secs`, and `child_alive` (live pid check at read time).
    `responsive` remains the heartbeat-age check, now kept fresh by
    the thread, so a healthy long gate reads responsive with its
    progress shown instead of as a false unresponsive state. The
    thread only writes the heartbeat file; it never touches
    controller state or transacts, and is stopped on every `run()`
    exit path.
  - #292 session model assertion (probe path). When a configured
    `variant_probe` replies with a full `provider/model` naming a
    different model than the assigned `agent_model`, the runner
    journals `model.degraded`, stops the session (pane + abort hook),
    and fences the attempt as a protocol failure with no corrective
    turn on the wrong model. Variant-only replies keep the existing
    degraded-only behavior, and sessions without a configured probe
    are unchanged. Note for operators: the OpenCode TUI root command
    has no `--model` flag (verified on 2.4.2: unrecognized), so for
    config-file launchers the pin file plus this assertion are the
    controls; the assertion bounds waste to the first model response
    on a mismatched session.
- Platform neutrality: liveness and gate progress are generic process
  state. No project, provider, model, or device-type assumptions.
  All RC22/3.0.0 behavior is otherwise unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc23`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc23-py3-none-any.whl` sha256
  `baf1db707b04464a02b3bb552e1d522802376a5d8023bb89995dd87add42c3fe`
- `codicil-3.0.0rc23.tar.gz` sha256
  `44ac146d61da71aec26dab98c2f589ea9d4bf3a3b4510068e60475e6c5d08300`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc23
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

- Full deterministic suite at the tagged tree: 117/117 across the
  recorded runs below, including the new
  `tests/test_runner_heartbeat_gates_291.py`
  (blocking real gate child: heartbeat advances repeatedly during the
  gate, `runner status` reports responsive with gate command,
  elapsed, and child liveness until exit; registry roundtrip) and
  `tests/test_session_model_assertion_292.py` (full-model mismatch
  stops and fences, match continues, variant-only reply degrades
  only, no-probe unchanged).
- Pre-fix, both suites failed against RC22 (no gate registry or
  heartbeat thread; probe compared only the variant part).
- Existing decisions/notifications (M9), worker lifecycle (M1),
  idle collection (#208), corrective (#159), runner liveness (#283),
  incremental replay, variant probe (#160, one expectation updated
  for the expanded probe contract), and supervisor handoff (#248)
  suites remain green.
- Disclosure: two full tagged-tree runs under host load ~12-21 each
  flaked in a different timing-sensitive file (`248` serve-socket
  startup on run 1; `m1` worker-fail timing and sustained rotation
  on run 2). Every flaking file passes standalone immediately after,
  including at load 20, and none of their paths changed in this cut
  beyond prompt text and the heartbeat thread.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc22` (or any earlier tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc23-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick` (plus `gate` details while a long gate runs).

Behavior notes on upgrade: `runner status` gains the additive `gate`
key (null when no gate runs). Projects whose `variant_probe` returns
full model strings may see wrong-model sessions stopped and fenced
where previously they only journalled `model.degraded`; variant-only
probe replies are behavior-identical to RC22.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.
The heartbeat thread cadence is internal (5s).

## 6. Compatibility considerations

- Journal compatibility (RC22 → RC23): no new event types, no payload
  changes, no reducer changes. Heartbeat/gate records are state files,
  not journal records. Cumulative constraints from RC7-RC22 records
  apply unchanged.
- Semantics preserved: gate execution, timeouts, exit codes, tick
  sequencing, heartbeat staleness threshold (120s), variant-probe
  degraded behavior for variant-only replies, and all RC22/3.0.0
  guarantees are unchanged.
- Python: same floor as RC22 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is `v3.0.0rc22` (`ff92e39`), installed the same way as §4.

- Direct rollback is supported: RC23 introduces no new event types or
  payload fields. A leftover `gate` field in the heartbeat file is
  ignored by RC22's status reader.
- Known rollback regressions: heartbeat again stalls during long
  synchronous gates (#291 returns), and full-model probe mismatches
  again degrade silently instead of fencing (#292 returns). Prefer
  staying on RC23.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #291 and #292 are carried and closed at this cut. The upstream
board has no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC23 into a project, editing project capacity, policy, or
service configuration, validating project workloads, or observing
project fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
