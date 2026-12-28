# Codicil 3.0.0rc12

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc12`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc12`, release identity: tag `v3.0.0rc12` (annotated), source
  revision `6c4cc94d609566ee7c468e68986acd34ced3c24a` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6`, `v3.0.0rc7`, `v3.0.0rc8`,
  `v3.0.0rc9`, `v3.0.0rc10`, `v3.0.0rc11` are unchanged and were not moved
  or re-tagged.
- Carries on top of `v3.0.0rc11`:
  - #284 idle-ended queue heads are woken. `Runner._window_head_prompts`
    runs each tick: when the durable FIFO head's lease is current, its
    session has settled idle/done, and the lane has no open window, no
    holders, and is not fenced, the runner prompts that session once
    per headship (lane/session/epoch/queued-at) to run `window open`
    now (or cancel so the next waiter proceeds). Agents blocked inside
    `--wait` show working/blocked and are never prompted; they resume
    by themselves. Previously an idle-ended head parked indefinitely in
    front of every waiter behind it, since idle finalization defers
    silently (#281) and `window_open` is agent-initiated. Advisory
    only: controller fence and FIFO admission still decide.
  - #284 queued holders cannot deadlock the window supervisor.
    `resources.drains_clear` gains `exclude_tickets`; both supervisor
    gates (execution windows in `Runner._resources`, acceptance
    windows in `_launch_acceptance_window`) exclude the opener ticket
    and every ticket queued for the lane. In the separate-resource
    geometry (lane drains an LLM service resource held by opener and
    queued implementers by claim reservation), those holders could
    never finish or release without their own windows, so the
    supervisor waited forever behind its own waiters. Excluded agents
    are already parked, stopping the service under them is the
    planned-outage shape (#270), and their holders stay recorded for
    admission. Non-queued holders still gate launch exactly as
    before. Execution-scoped implementer windows use the ordinary
    acquire path and never hit this gate; the fix covers the
    claim-time and acceptance supervisor paths where the gate exists.
  - Window guidance prompt and `docs/configuration.md` document both
    behaviors.
- Platform neutrality: both mechanisms read only generic journal
  state (window queue places, lease generations, ledger holders).
  No project, provider, model, or device-type assumptions. RC11
  liveness/escalation, RC10 plan validation, RC9 guarantees, RC8
  recovery guarantees, and RC7 scheduling/fairness guarantees are
  unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc12`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc12-py3-none-any.whl` sha256
  `cdf1b79c6e51331847ec67f3e70ce3a1d6c18822bc4c8ebb0cefbe9a2b258b03`
- `codicil-3.0.0rc12.tar.gz` sha256
  `43a4d26ed87d1c93c78fc7d38d181220afd29938c8292a5ce8fec3041b4efaeb`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc12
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
`3.0.0rc12`; console scripts run; source inspection confirmed the #284
changes and RC11-carried changes are present in the installed package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 107/107 green,
  including the new `tests/test_window_queue_wakeup_284.py` (6 tests:
  `drains_clear` exclusion counts, supervisor launching past a queued
  holder while the holder stays recorded for admission, non-queued
  holder still gating, head prompted exactly once with the
  second-in-queue not prompted, working head not prompted, busy lane
  not prompting its head).
- Pre-fix, the new suite failed 5 of 6 against `v3.0.0rc11` (supervisor
  never launched past the queued holder; no head-prompt mechanism),
  reproducing both gaps in the separate-resource geometry.
- Existing fair-window (#277), resource-window (#267), window-drain
  (#276), gate/window (#272-#274), idle (#270), device-lane (#210),
  runner-liveness (#283), and dead-holder (#177) suites remain green
  unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc11` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc12-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

Behavior notes on upgrade:

- Idle-ended queue heads receive one prompt per headship on the first
  tick after upgrade when their lane is free; agents blocked inside
  `--wait` are unaffected.
- Claim-time/acceptance window supervisors blocked only by their own
  opener/queued holders launch on the next tick after upgrade;
  supervisors blocked by non-queued holders keep waiting and keep
  their drain-block decision.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.

## 6. Compatibility considerations

- Journal compatibility (RC11 → RC12): no new event types and no
  payload changes. Both changes are live-derivation only (runner
  tick behavior and a pure ledger predicate). Journals replay
  identically in both directions subject to the cumulative
  constraints recorded for RC7-RC11.
- Semantics preserved: FIFO acquisition order, fairness gate,
  planned-outage pauses, drain marking/lifting, and all RC7-RC11
  guarantees are unchanged. The exclusion affects only whether a
  supervisor launches; admission, capacity accounting, and holder
  records are untouched, and a queued agent whose service stops under
  it is covered by the existing planned-outage idle pause.
- Python: same floor as RC11 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc11` (`1cecf7b`),
installed the same way as §4.

- Direct rollback is supported: RC12 introduces no new event types or
  payload fields.
- Known rollback regressions: idle-ended queue heads again park
  without a wake-up (#284 gap 1), and claim-time/acceptance
  supervisors again deadlock behind queued holders in the
  separate-resource geometry (#284 gap 2). Prefer staying on RC12.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #284 is carried and closed at this cut; #270 through #283 remain
closed. The upstream board has no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC12 into a project, editing project capacity, policy, or
service configuration, validating project workloads, or observing
project fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
