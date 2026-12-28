# Codicil 3.0.0rc18

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc18`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc18`, release identity: tag `v3.0.0rc18` (annotated), source
  revision `d54ccaa6372668e209304132d936de46a0de115b` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6`, `v3.0.0rc7`, `v3.0.0rc8`,
  `v3.0.0rc9`, `v3.0.0rc10`, `v3.0.0rc11`, `v3.0.0rc12`, `v3.0.0rc13`,
  `v3.0.0rc14`, `v3.0.0rc15`, `v3.0.0rc16`, `v3.0.0rc17` are unchanged and
  were not moved or re-tagged. (The RC17 record's replay discussion is
  superseded by this cut where it claimed free-time drain lifting was
  replay-neutral; the RC17 record itself is immutable history.)
- Carries on top of `v3.0.0rc17`:
  - #290 `resource.free` no longer lifts orphan-window drains. The
    #289 retirement of window records stands, but marked drains stay
    drained and listed in `window_drains` (fail-closed) until the
    owner's reopen+close lifts them through the normal deferred path
    or a maintainer resumes the drain target. This preserves the
    exact drained state pre-upgrade journals emitted later
    `window.open` events against (those opens omitted `drains`
    precisely because the providers were already drained), so replay
    of an old journal cannot drop protection for a still-active
    window.
  - #290 replay reconstruction. Every replay (`Controller.state()` and
    transactions) re-marks automatic drains for still-open windows
    from declared lane drains, mirroring `window_open`'s computation
    at open time: closure drains not in the closure and not already
    drained are marked auto by the window ticket and listed in
    `window_drains`. Idempotent per replay, deterministic order,
    manual drains never claimed. This covers journals where drains
    were lifted after an open by any path (old free semantics, a
    manual resume during an active window) while the window is
    still active.
- Platform neutrality: both mechanisms read only generic ledger and
  capacity state. No project, provider, model, or device-type
  assumptions. RC17 orphan retirement/resume, RC16 declared-mode
  retirement, and all earlier guarantees are unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc18`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc18-py3-none-any.whl` sha256
  `f812c58478f55762772dfc4b53e99a094d5961bc42f8ae560e09ca6c39266bc3`
- `codicil-3.0.0rc18.tar.gz` sha256
  `d49c5e6e50920b730fce43d13755e1b6ee98d78b69a07f7c47a44723214e62e7`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc18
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
`3.0.0rc18`; console scripts run; source inspection confirmed the #290
changes and RC17-carried changes are present in the installed package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 113/113 green,
  including the new `tests/test_replay_window_drains_290.py` (4 tests:
  free keeping orphan drains drained with reopen+close lifting via the
  normal path, old-journal-shape replay preserving active-window
  protection, reconstruction after a manual resume with drain
  ownership asserted, manual drains untouched by reconstruction).
- Pre-fix, the free-keeps-drains and reconstruction tests failed
  against `v3.0.0rc17` (drains lifted at free; no reconstruction),
  reproducing the replay divergence end state.
- Existing orphan-window (#289, updated to kept-drained semantics),
  resource-window (#267), window-drain (#276), fair-window (#277),
  queue wake-up (#284), drain gate (#285), and journal suites remain
  green unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc17` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc18-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged; replay
   reconstruction re-marks any active window whose declared drains
   are currently undrained.
4. Verify: `codic doctor` reports healthy, `codic runner status`
   shows a fresh `last_tick`, and `codic window status` shows the
   active window's drains drained.

Behavior notes on upgrade:

- Upgrading with an active window whose drains were lifted by the
  RC17 replay path (the #290 field state) restores protection at
  first state read: the drain targets report drained again under the
  active window's ticket. Claims admitted in the interim under RC17
  keep their journalled history; remediation belongs to project
  operations.
- Orphan drains kept at free lift when the owner reopens and closes
  its window (deferred to the next verified free when restoration is
  required) or when a maintainer resumes the drain target directly.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.

## 6. Compatibility considerations

- Journal compatibility (RC17 → RC18): no new event types and no
  payload changes. Replay derivation changes in exactly the two
  places above, both restoring the pre-RC17 live drained state for
  active windows: RC17 replay of an old journal could show an active
  window with providers undrained; RC18 replay shows them drained,
  matching what the emitting release's live state held. RC18 journals
  replay under RC17 with the RC17 semantics (free lifts orphan
  drains); cumulative constraints from RC7-RC17 records otherwise
  apply unchanged.
- Semantics preserved: FIFO order, fairness gate, drain marking at
  live open time, supervisor gates, orphan retirement/resume (#289),
  and all RC7-RC17 guarantees are unchanged. Reconstruction is
  idempotent and never claims manual drains or lifts anything.
- Python: same floor as RC17 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc17` (`5ffabaa`),
installed the same way as §4.

- Direct rollback is supported: RC18 introduces no new event types or
  payload fields, and reconstruction journals nothing (derived state
  only), so an RC18 journal replays under RC17 with RC17 semantics.
- Known rollback regression: replaying pre-upgrade journals again
  drops active-window drain protection at the old free (#290
  returns). Prefer staying on RC18, especially across upgrades with
  active windows.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #290 is carried and closed at this cut; #270 through #289 remain
closed. The upstream board has no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC18 into a project, editing project capacity, policy, or
service configuration, validating project workloads, or observing
project fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
