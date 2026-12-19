# Codicil 3.0.0rc13

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc13`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc13`, release identity: tag `v3.0.0rc13` (annotated), source
  revision `8a8a6fbe3e3ec6f4a2d3c3d338f372ad0fd6ad13` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6`, `v3.0.0rc7`, `v3.0.0rc8`,
  `v3.0.0rc9`, `v3.0.0rc10`, `v3.0.0rc11`, `v3.0.0rc12` are unchanged and
  were not moved or re-tagged. (The RC12 record's statement that
  execution-scoped windows never hit the drain gate is superseded by
  this cut; the RC12 record itself is immutable history.)
- Carries on top of `v3.0.0rc12`:
  - #285 execution-scoped worker windows pass the same drain gate as
    supervisors. In `Runner._resources`, the ordinary pre-exec branch
    now checks, whenever the lane has an open execution window, that
    the lane's declared drains (minus the lane closure) are clear of
    holders before `resource_acquire` and hook launch. The opener
    ticket(s) and tickets queued for the lane are excluded (#284
    semantics); unrelated non-queued holders on a drain target park
    the launch behind the visible drain-block note/decision until
    they finish, release, or queue themselves. Previously the
    worker-session holder (kind="worker") never matched the
    kind="window" supervisor branch, so an execution-scoped window
    stopped the shared serving resource under active unrelated
    holders seconds after opening. Lanes with no open window keep
    the ordinary acquire path unchanged.
- Platform neutrality: the gate reads only generic ledger state
  (open windows, queue places, holders, declared drains). No project,
  provider, model, or device-type assumptions. RC12 head wake-up,
  RC11 liveness/escalation, and all earlier guarantees are unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc13`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc13-py3-none-any.whl` sha256
  `c425cb9642a55aeae44fbf92c55e7e302a5e2e2bb390ef49091242d37328a2e5`
- `codicil-3.0.0rc13.tar.gz` sha256
  `337594ff11871975055ba8cdf8a6be0d607647d67cdcb0ad6c2bda56a17ab0af`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc13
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
`3.0.0rc13`; console scripts run; source inspection confirmed the #285
gate on both launch paths and the RC12-carried changes are present in
the installed package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 108/108 green,
  including the new `tests/test_execution_window_drain_gate_285.py`
  (3 tests: execution window gated by non-queued holders and launching
  after queued exclusion plus holder release with the queued holder
  still recorded, opener-only window launching, no-window lane
  acquiring ungated exactly as before).
- Pre-fix, the gating test failed against `v3.0.0rc12` with the
  pre-exec hook launched while both non-queued holders were active,
  reproducing the field sequence.
- Existing window-queue wake-up (#284), fair-window (#277),
  resource-window (#267), window-drain (#276), gate/window
  (#272-#274), device-lane (#210), and window-backoff (#178) suites
  remain green unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc12` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc13-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

Behavior notes on upgrade:

- An execution-scoped window whose pre-exec launch is now gated by
  unrelated holders stays reserved (window open, drains marked) with
  the lane not yet ready; the agent's `--wait` ready-poll keeps
  waiting within its timeout, and the drain-block decision names the
  gating holders. Agents that queued behind it are unaffected.
- Windows on lanes whose drain targets have only opener/queued
  holders launch on the next tick, exactly as under RC12.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.

## 6. Compatibility considerations

- Journal compatibility (RC12 → RC13): no new event types and no
  payload changes; the gate is live runner behavior over existing
  ledger state. Journals replay identically in both directions
  subject to the cumulative constraints recorded for RC7-RC12. Under
  RC12 the same journal simply launches the pre-exec hooks without
  the gate (the #285 behavior).
- Semantics preserved: window open/enqueue/close, FIFO order,
  fairness gap, planned-outage pauses, supervisor gates (#284), and
  ordinary assignment-scoped acquire are unchanged. The gate delays
  only the pre-exec launch of a lane with an open execution window;
  admission and holder accounting are untouched.
- Python: same floor as RC12 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc12` (`6c4cc94`),
installed the same way as §4.

- Direct rollback is supported: RC13 introduces no new event types or
  payload fields.
- Known rollback regression: execution-scoped windows again launch
  pre-exec hooks without the drain gate (#285 returns). Prefer
  staying on RC13.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #285 is carried and closed at this cut; #270 through #284 remain
closed. The upstream board has no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC13 into a project, editing project capacity, policy, or
service configuration, validating project workloads, or observing
project fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
