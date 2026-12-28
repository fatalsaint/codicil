# Codicil 3.0.0rc7

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc7`. Release delivery ends here: deployment into
any project fleet, project configuration changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc7`, release identity: tag `v3.0.0rc7` (annotated), source
  revision `52abe19c9fee33cac38a5b8d8b014d54f2b23d4e` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6` are unchanged and were not moved or
  re-tagged.
- Carries on top of `v3.0.0rc6`:
  - #277 durable FIFO window queue: `codic window open --wait` now takes a
    journalled queue place (`window.enqueue`) before polling, bound to the
    caller's lease generation. Only the queue head may acquire a busy lane;
    poll timing never decides priority. Places survive runner restarts and
    die with their lease (attempt-fail, expiry, requeue, submit,
    quarantine, cancel purge them in the reducer; a reconciler sweep drops
    abandoned places). New `codic window cancel` verb; `window status`
    shows holders and queue positions.
  - #277 provider fairness gate: after a window closes on a lane with
    declared `drains`, the next `window.open` is refused while assessment
    work that entered the pipeline before the close depends on a drained
    provider with no alternative route. The gap is bounded by the new
    per-lane `window_fairness_secs` (default 900, 0 disables): at the cap
    the lane proceeds, so device work cannot starve either. Work with an
    alternative eligible route, work that itself needs the lane
    (validation), and held/quarantined tickets never count as displaced.
    Aging uses a new durable `assess_since` stamp that survives
    review-to-approval-to-merge stage hops.
  - #277 cooperative yield: a holder past the fairness horizon with
    displaced backlog waiting receives one advisory per window (visible
    decision `window-yield:<lane>`, lifecycle note, best-effort session
    prompt). Advisory only: no forced preemption, no mandatory short
    expiry. Existing `window_max_hold_secs` wedge and lease fencing remain
    the safety mechanisms. Limits: a holder that cannot safely yield keeps
    the lane until its phase ends or safety expiry intervenes; already
    running dependent agents are paused by the pre-exec hook as a planned
    outage (see RC6/#270), while new launches are refused or deferred.
  - #277 provider race closed: launch authorization re-checks drained
    state immediately before starting an agent (fresh ledger read), at the
    mock `_launch` choke point, in `_lane_ready`, in the native implement
    start (with pending deferral, no attempt burned), and in mock/native
    review and approval dispatch. A provider drained since selection can
    no longer be launched against on a stale observation.
  - #277 runner order: pending reviews, approvals, and integration
    dispatch before additional implementation claims when assessment
    backlog exists, aging-bounded after two deferrals of a claimable
    implementer (lifecycle counter). Implements still run later in the
    same tick with remaining slots.
- Platform neutrality: all mechanisms read only generic capacity and
  ledger primitives (declared `drains`, `depends_on`, window queue in
  journal state, lease generations). No project, provider, model, or
  device-type assumptions.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc7`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc7-py3-none-any.whl` sha256
  `003c1ace9772b4501ec86587fcfe067e27376305e9dd9410c8da51201b7b8c17`
- `codicil-3.0.0rc7.tar.gz` sha256
  `c759783351cb1fa3b9d6ef4dedc40c0243f8bbee006ba16c68a4612d772fbf0b`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc7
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
`3.0.0rc7`; console scripts run; source inspection confirmed the #277
queue/fairness/yield/race changes and the RC6-carried changes are present
in the installed package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 102/102 green (2026-12-17),
  including the new `tests/test_fair_windows_277.py` (12 tests: FIFO and
  head-only acquisition, restart order, lease-death purges for cancel /
  attempt-fail / quarantine, polling cannot jump the queue, fairness gap
  across review/approval/merge stages, fairness cap reverse-starvation,
  alternative-route exclusion, lane-requiring validation exclusion, launch
  drain re-check, assessment-first dispatch with aging, yield advisory
  once per window, queue preserved across failed restore and quarantine).
- Existing window, planned-outage, policy-consistency, gate, claim
  arbitration, qualification, silent-holds, and handoff suites remain
  green unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc6` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc7-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy.

Behavior notes on upgrade:

- `codic window open --wait` now enqueues durably before polling. Agents
  that open with `--wait 0` bypass the queue only when it is empty;
  otherwise they are refused with their would-be position. In-flight
  holders are unaffected.
- Lanes with `drains` and `window_fairness_secs` unset get the 900s
  default recovery gap and yield horizon. Set
  `[resources.<lane>] window_fairness_secs = 0` to restore exact RC6
  window behavior on a lane.
- Pending reviews/approvals/integration dispatch ahead of new implement
  claims on contended ticks (aging-bounded). No methodology or stage
  progression is imposed.

## 5. Configuration requirements

No new required keys. One new optional key:

| Key | Role in this cut |
|---|---|
| `[resources.<lane>] window_fairness_secs` | Provider-recovery gap after a close and cooperative-yield horizon (#277). Default 900; 0 disables both. |

Relevant existing keys, unchanged semantics: `[resources.<lane>] drains`,
`window_scoped`, `window_max_hold_secs`, `window_wait_timeout_secs`,
`[models.<m>] depends_on` / `[providers.<p>] depends_on`.

## 6. Compatibility considerations

- Journal compatibility (RC6 → RC7): two new event types,
  `window.enqueue` and `window.dequeue`. An RC7 journal containing either
  cannot be replayed by the RC6 binary (unknown event type, fail-closed).
  Fleets that never enqueue a waiter keep direct RC6 rollback. The
  `assess_since` ticket stamp and `window_queue` / `window_closed_at`
  ledger keys are derived state (replay products), not payload fields, so
  they add no further constraints beyond the cumulative ones from RC6
  (`window.open` `drains` field).
- Semantics preserved: lanes without `drains` see only the queue change;
  with `window_fairness_secs = 0` and no queue use, behavior matches RC6.
- Python: same floor as RC6 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc6` (`a4a8141`),
installed the same way as §4.

- Direct rollback is supported when the RC7 journal contains no queue
  events and no RC6+ `window.open` drains payloads (see §6). Check before
  rolling back:

  ```sh
  python3 - <<'PY'
  import json, glob
  for p in sorted(glob.glob(".codic/state/events/*.json")):
      e = json.load(open(p))
      if e.get("type") in ("window.enqueue", "window.dequeue"):
          print("blocked (queue):", p)
      if e.get("type") == "window.open" and e.get("payload", {}).get("drains"):
          print("blocked (drains):", p)
  PY
  ```

- If such events exist, restore the snapshot taken before the RC7 upgrade
  (or keep the runner on RC7) before reinstalling RC6.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #270 through #277 are all carried and closed at this cut; the
upstream board has no open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC7 into a project, editing project capacity or policy files,
validating project workloads, or observing project fleet progress. Those
are the project operations owner's responsibilities and should be
coordinated separately.
