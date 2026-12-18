# Codicil 3.0.0rc11

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc11`. Release delivery ends here: deployment into
any project fleet, project configuration changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc11`, release identity: tag `v3.0.0rc11` (annotated), source
  revision `1cecf7b07a26e470d2b4b5ecd96861e7592b7642` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6`, `v3.0.0rc7`, `v3.0.0rc8`,
  `v3.0.0rc9`, `v3.0.0rc10` are unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc10`:
  - #283 runner liveness is observable from every launch mode.
    `Runner.run()` writes its pid to `.codic/state/runner.pid` (removed
    on clean exit when it still names itself), so foreground and direct
    launches register exactly like `boot`'s detached child. Every tick
    persists `.codic/state/lifecycle/runner-heartbeat.json`
    `{pid, at, log}` (log from `/proc/self/fd/1` when stdout is a file,
    so a direct launch's redirect target is recorded). `codic runner
    status` now reports `running` (pid alive), `responsive` (heartbeat
    age ≤ 120s), `last_tick`, `heartbeat_age_secs`, `pid`, and `log`,
    keeping the previous `running`/`pid`/`log` keys. A healthy direct
    runner no longer reports `pid: null`; a dead runner leaves a stale
    heartbeat naming its pid and last tick; a hung runner reads
    running-but-not-responsive. `runner stop` also works for direct
    launches now that the pidfile is universal.
  - #283 workers have a non-failing infrastructure escalation path.
    `Controller.escalate` (lease-fenced: only the current holder of a
    ticket's lease) opens a journalled
    `worker-escalation:<ticket>` decision (kind `infrastructure`,
    severity `high`, `blocker=false`). The runner's existing decision
    sync notifies the configured hook for every open decision, so
    Operations sees it; the lease, attempt, and any durable window
    wait are untouched. Duplicate open escalations refuse with the
    in-progress state named; stale epochs refuse via the fence.
    `codic escalate <ticket> --worker <w> --epoch <n> --reason "..."`
    is the worker verb.
  - #283 producer-opened decisions resolve by id. `codic decide
    <stable-id>` now resolves open journal decisions that are not
    derived blocker conditions (worker escalations, window yields)
    by acking and resolving them directly. This also fixes a latent
    composition seam bug found during verification: core `cmd_decide`
    referenced `_human_decisions`, defined only in Fleet and never
    injected, so composed `codic decide` raised `NameError`;
    `codicil_cli.build()` now injects the fleet helper.
  - #283 safe-wait behavior is documented and injected. The device
    window guidance prompt now tells workers to heartbeat their own
    lease while queued (`codic heartbeat`, which already existed),
    to check `codic runner status`, and to escalate rather than
    cancel a durable wait or fail an attempt on suspected runner
    death. `docs/configuration.md` states the same contract plus
    supervision guidance: Codicil does not auto-restart a dead
    runner; run it under systemd/supervisord (or equivalent) with
    restart-on-failure. Queue places already survived a restart
    while lease/session stayed live (lease-death purge only) and
    duplicate `--wait` processes already collapsed to the single
    durable place; both are now stated and regression-covered
    instead of relying on out-of-band discovery.
- Platform neutrality: liveness records are generic state files;
  escalation is a generic fenced decision. No project, provider,
  model, or device-type assumptions. RC10 plan validation, RC9
  cancelled-ticket and window-wait guarantees, RC8 recovery
  guarantees, and RC7 scheduling/fairness guarantees are unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc11`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc11-py3-none-any.whl` sha256
  `5df1c0314112b37ec44d3fb1a4c6246f057994f84dbd87631acf30ffe646d5b8`
- `codicil-3.0.0rc11.tar.gz` sha256
  `db445f69bbf96512aacacccbda0f464a02981786e9ff821aabc56772bf273803`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc11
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
`3.0.0rc11`; console scripts run including `codic escalate --help`;
source inspection confirmed the #283 changes and RC10-carried changes
are present in the installed package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 106/106 green,
  including the new `tests/test_runner_liveness_283.py` (8 tests:
  `run()` pidfile+heartbeat with status fields, bare-tick
  heartbeat+pidfile registration, dead vs alive-but-stale status
  distinction, empty-records status, escalate opens/duplicates-refused/
  stale-refused and `decide`-by-id resolution, escalate CLI, queue
  place survival across a runner outage under worker heartbeat with
  duplicate-enqueue collapse, safe-wait guidance injected).
- Pre-fix, the new suite failed against `v3.0.0rc10` (no heartbeat
  records, status reading only the boot pidfile, no escalate verb or
  controller method), matching the report's code-path claims, each of
  which was also verified by inspection.
- Existing surface-split, import-boundary, decisions (M9),
  fair-window (#277), resource-window (#267), window-drain (#276),
  idle (#270), and lifecycle suites remain green unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc10` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc11-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows `running: true` with a fresh `last_tick`.

Behavior notes on upgrade:

- `codic runner status` gains `last_tick`, `heartbeat_age_secs`, and
  `responsive` keys; `running`/`pid`/`log` are preserved. Scripts
  parsing the old three keys keep working.
- A direct-launched runner from the previous release still running
  does not write the new records until it is restarted under RC11;
  status then reports the heartbeat-derived pid/last_tick. Restart
  the runner during upgrade (step 3) to register immediately.
- Workers receive the safe-wait guidance on their next device-window
  launch prompt; no prompt or project change is required.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.
The escalation notification rides the existing
`[notifications]` hook configuration (open decisions are notified by
the runner's decision sync, unchanged).

## 6. Compatibility considerations

- Journal compatibility (RC10 → RC11): no new event types. Escalation
  journals the existing `decision.open` event with the standard
  payload shape, so RC10-and-earlier binaries replay RC11 journals
  (an escalation decision simply appears in their state; their
  `decide` verb retains the pre-existing NameError defect for
  producer-opened decisions, fixed only in RC11's composed CLI).
  Pidfile/heartbeat are state files, not journal records. Cumulative
  constraints from RC7-RC10 records apply unchanged.
- Semantics preserved: lease fencing, window queue purge on lease
  death, planned-outage pauses, and all RC7-RC10 behavior are
  unchanged. The heartbeat write is best-effort and file-local; it
  cannot block or fail a tick.
- Python: same floor as RC10 (3.14 tested; stdlib-only runtime). The
  heartbeat log capture uses `/proc/self/fd/1` opportunistically and
  silently omits the field elsewhere.

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc10` (`c73249b`),
installed the same way as §4.

- Direct rollback is supported: RC11 introduces no new event types or
  payload fields. Remove `.codic/state/runner.pid` and
  `.codic/state/lifecycle/runner-heartbeat.json` if a stale heartbeat
  from RC11 would confuse RC10-era status reads (RC10 status reads
  only the pidfile; a leftover heartbeat is ignored by it).
- Known rollback regressions: direct-launch runners again report
  `running: false` from status (#283 returns), no escalate verb, and
  `codic decide` again raises its pre-existing NameError in the
  composed CLI. Prefer staying on RC11.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #283 is carried and closed at this cut; #270 through #282 remain
closed. The upstream board has no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC11 into a project, editing project capacity, policy, or
service/supervisor configuration, validating project workloads, or
observing project fleet progress. Supervision integration (systemd
units and the like) is project operations work; Codicil documents the
contract but ships no service definitions. Those are the project
operations owner's responsibilities and should be coordinated
separately.
