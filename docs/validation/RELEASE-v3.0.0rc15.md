# Codicil 3.0.0rc15

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc15`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc15`, release identity: tag `v3.0.0rc15` (annotated), source
  revision `0ba8243cce62aabc6f4a5a5e04f6283038e759cb` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6`, `v3.0.0rc7`, `v3.0.0rc8`,
  `v3.0.0rc9`, `v3.0.0rc10`, `v3.0.0rc11`, `v3.0.0rc12`, `v3.0.0rc13`,
  `v3.0.0rc14` are unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc14`:
  - #287 own-window holders defer finalization while their window is
    active. In idle finalization, a settled session whose ticket holds
    an open execution window on a lane in its active phase
    (acquiring/ready) no longer proceeds to finalize: the idle clock
    pauses (queue-waiter shape), lease renewal continues for the
    active window, and the runner prompts the session once per window
    to close the window when the device workload is done. A reserved
    but never-acquired window (phase free, the #286 timed-out-wait
    shape) still reaches finalization exactly once as before.
  - #287 open-window submit refusals defer instead of attempt-failing.
    `_finalize_worker_outcome` now checks for an open own window
    before the infra attempt-fail conversion: submit cannot succeed
    while the window is open (#267), so the outcome keeps the intent,
    attempt, session, and window, throttles the retry by restarting
    the idle clock, and prompts once per window. No duplicate attempt
    can start beside a device workload the platform cannot track
    detached (the verified restore hook remains the enforcement
    point when the window eventually closes; a still-running payload
    at force-close surfaces there as the existing exit-6 busy path,
    and the abort hook remains the explicit stop for dead attempts).
  - The #286 own-window outage exemption itself is unchanged:
    own-window holders are still not outage-paused; they defer only
    against finalization, per the reporter's requested deferral path.
- Platform neutrality: both mechanisms read only generic ledger and
  session state (open windows, lane phases, lease fences). No
  project, provider, model, or device-type assumptions. RC14 bounded
  pause and renewal gating, RC13 drain gate, RC12 head wake-up, and
  all earlier guarantees are unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc15`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc15-py3-none-any.whl` sha256
  `3d5760dedff06265cca45dcd7748466e1e040bdbe32fb1eae4ae79bfca4a9062`
- `codicil-3.0.0rc15.tar.gz` sha256
  `cb100f729105f31befe5f072b839715d13bc687be6a4e134cc3f0c125843ea20`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc15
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
`3.0.0rc15`; console scripts run; source inspection confirmed the #287
deferral and outcome backstop and the RC14-carried changes are present
in the installed package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 110/110 green,
  including the new `tests/test_own_window_finalize_287.py` (3 tests:
  active-window holder defers with lease renewal and one prompt, then
  finalizes after close; phase-free refusal defers and throttles with
  attempt count unchanged; direct outcome deferral keeps the intent).
- Pre-fix, all 3 failed against `v3.0.0rc14` (finalize invoked under
  the active window, refusal converted to attempt-fail), reproducing
  the reported sequence.
- Existing idle-holder (#286), planned-outage (#270), window-wait
  submission (#281), queue wake-up (#284), drain gate (#285), idle
  collection (#208), and zombie lease (#227) suites remain green
  unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc14` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc15-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

Behavior notes on upgrade:

- Settled sessions holding an active own window receive one prompt
  per window on the first tick after upgrade and defer until they
  close the window; no attempt is failed in the transition.
- Attempts already attempt-failed under RC14 in this shape keep their
  journalled history; the retry attempt proceeds normally. A payload
  still running from the old attempt remains visible to operations
  through the restore busy path until it exits.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.

## 6. Compatibility considerations

- Journal compatibility (RC14 → RC15): no new event types and no
  payload changes. Lifecycle notes (`own_window_deferred`) are state
  files, not journal records. Journals replay identically in both
  directions subject to the cumulative constraints recorded for
  RC7-RC14. Under RC14 the same journal simply finalizes eagerly
  again (the #287 behavior).
- Semantics preserved: #286 bounded pause and renewal gating,
  #281 queue-waiter deferral, #267 submit refusal while a window is
  open, and all RC7-RC14 guarantees are unchanged. The outcome
  deferral applies only while an own window is open, during which
  submit cannot succeed in any case.
- Python: same floor as RC14 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc14` (`05ccd66`),
installed the same way as §4.

- Direct rollback is supported: RC15 introduces no new event types or
  payload fields.
- Known rollback regression: settled own-window holders again
  finalize under live workloads and convert submit refusals to infra
  attempt-fails with duplicate attempts (#287 returns). Prefer
  staying on RC15.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #287 is carried and closed at this cut; #270 through #286 remain
closed. The upstream board has no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC15 into a project, editing project capacity, policy, or
service configuration, validating project workloads, or observing
project fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
