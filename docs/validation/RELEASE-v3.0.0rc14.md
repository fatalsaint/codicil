# Codicil 3.0.0rc14

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc14`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc14`, release identity: tag `v3.0.0rc14` (annotated), source
  revision `05ccd6629722cd9ad7458f570387cf76306f6e4f` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6`, `v3.0.0rc7`, `v3.0.0rc8`,
  `v3.0.0rc9`, `v3.0.0rc10`, `v3.0.0rc11`, `v3.0.0rc12`, `v3.0.0rc13` are
  unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc13`:
  - #286 lease renewal stops for settled sessions. Finalization
    heartbeat renewal now runs only for in-flight sessions
    (working/blocked/unknown) and for durable window waiters (queued
    place keeps lease+place alive, #281/#283), with the one-shot
    zombie-lease reclaim exemption preserved (`leased_to is None`
    re-attaches exactly once, #227). A completed idle/done worker with
    no pending wait no longer renews indefinitely; its lease expires
    naturally if finalization does not land first.
  - #286 the planned-outage pause is bounded. Pause duration is capped
    at `max(idle_grace + correction_grace, lease_ttl/3)`, tracked by an
    `outage_since` lifecycle stamp. Past the bound a settled worker
    finalizes from its worktree (controller-side collection needs no
    model service) and releases its claim holders, so a completed
    worker can no longer deadlock another ticket's drain gate (#285)
    behind it forever. Within the bound the #270 pause is unchanged.
    The separate queue-waiter deferral (#281) is unaffected.
  - #286 own-window holders are not paused. A ticket whose own open
    window causes the outage classification takes the normal
    completion path immediately instead of freezing behind its own
    window after a wait timeout.
- Platform neutrality: all three mechanisms read only generic session
  state, lease fences, and journalled outage/window state. No project,
  provider, model, or device-type assumptions. RC13 drain gate, RC12
  head wake-up, RC11 liveness/escalation, and all earlier guarantees
  are unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc14`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc14-py3-none-any.whl` sha256
  `d2613fe8d26ea39d16d0ff4378c96780d6cbad36c8e46ddeff4ad53b1af09018`
- `codicil-3.0.0rc14.tar.gz` sha256
  `d4f31e5dec3148f7c49a8bba21069b1e718e89e8be8717ec484c1e9d14f53107`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc14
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
`3.0.0rc14`; console scripts run; source inspection confirmed the #286
changes and RC13-carried changes are present in the installed package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 109/109 green,
  including the new `tests/test_idle_holder_deadlock_286.py` (5 tests:
  past-bound idle worker finalizes despite outage and releases its
  holder, within-bound pause holds with the stamp recorded, heartbeat
  gating by session state including queued-waiter renewal and
  in-flight renewal, own-window holder reaches the completion path,
  field-shape sequence where the idle holder's finalization clears
  the other ticket's drain gate).
- Pre-fix, all 5 failed against `v3.0.0rc13` (finalize never invoked
  past the bound, no stamp, idle renewal continued, own-window holder
  frozen, gate never cleared), reproducing the reported circular wait.
- Existing idle/planned-outage (#270), idle collection (#208),
  fair-window (#277), queue wake-up (#284), drain gate (#285),
  runner liveness (#283), zombie lease (#227), lease (#161), and
  corrective (#159) suites remain green unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc13` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc14-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

Behavior notes on upgrade:

- A fleet already deadlocked in the #286 shape (idle completed holder
  blocking a drain gate) recovers without operator worker-end: past
  the bound the holder finalizes and releases, but the bound clock
  (`outage_since`) starts at first observation under RC14, so recovery
  can take up to the bound (default lease_ttl 3600s → 1200s) unless
  Operations intervenes sooner.
- Settled idle workers stop receiving heartbeat events; lease
  deadlines for such tickets now run down unless finalization lands
  first (the normal outcome within grace).

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.
The pause bound derives from existing `idle_grace_secs`,
`correction_grace_secs`, and `lease_ttl_secs`.

## 6. Compatibility considerations

- Journal compatibility (RC13 → RC14): no new event types and no
  payload changes. `outage_since` is lifecycle file state, not
  journalled. Journals replay identically in both directions subject
  to the cumulative constraints recorded for RC7-RC13; fewer
  `ticket.heartbeat` events are simply journalled for settled
  sessions.
- Semantics preserved: in-flight renewal, zombie reclaim, gone-session
  fencing, queue-waiter deferral and renewal, planned-outage pause
  within the bound, and all RC7-RC13 guarantees are unchanged.
- Python: same floor as RC13 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc13` (`8a8a6fb`),
installed the same way as §4.

- Direct rollback is supported: RC14 introduces no new event types or
  payload fields. Lifecycle `outage_since` stamps are ignored by RC13.
- Known rollback regression: settled idle workers again renew
  indefinitely and pause without bound behind drain gates (#286
  returns). Prefer staying on RC14.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #286 is carried and closed at this cut; #270 through #285 remain
closed. The upstream board has no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC14 into a project, editing project capacity, policy, or
service configuration, validating project workloads, or observing
project fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
