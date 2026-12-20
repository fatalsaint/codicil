# Codicil 3.0.0rc17

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc17`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc17`, release identity: tag `v3.0.0rc17` (annotated), source
  revision `5ffabaa21d755a99e0f779ed79d84ce742a5e19a` on
  `phase5-policy-lifecycle`.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2`, `v3.0.0rc3`,
  `v3.0.0rc4`, `v3.0.0rc5`, `v3.0.0rc6`, `v3.0.0rc7`, `v3.0.0rc8`,
  `v3.0.0rc9`, `v3.0.0rc10`, `v3.0.0rc11`, `v3.0.0rc12`, `v3.0.0rc13`,
  `v3.0.0rc14`, `v3.0.0rc15`, `v3.0.0rc16` are unchanged and were not moved
  or re-tagged.
- Carries on top of `v3.0.0rc16`:
  - #289 `resource.free` retires orphan window records. The verified
    restoration endpoint now clears any `windows` still listed on the
    lane (their holders were removed by fail/release/free paths; live
    window holders keep a lane out of draining, so listed records at
    free are orphans by construction) and folds their marked drains
    into the deferred `drain_lift` the free already processes, so
    auto drains lift and manual drains stay untouched (#276
    accounting preserved). Previously the orphan record let a queued
    ticket acquire underneath it while blocking the orphaned ticket's
    own reopen, and stranded its drains.
  - #289 `window_open` defines deterministic orphan behavior. A
    same-ticket record with no live holder may resume on the same
    lease (queue gate still applies; the reducer replaces any
    same-ticket record under another session key instead of
    duplicating it). A record with a live holder still rejects as a
    duplicate. A different ticket's orphan record refuses the open
    with the orphan named, retryable after reconciliation (free
    retires it, or the owner closes/resumes it).
- Platform neutrality: both mechanisms read only generic ledger
  state (window records, holders, queue places). No project,
  provider, model, or device-type assumptions. RC16 declared-mode
  retirement, RC15 own-window deferral, and all earlier guarantees
  are unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc17`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc17-py3-none-any.whl` sha256
  `00f6f8de74eb41e3148f83382b896c85a132a347f4c93d9f4f0dd0568dc28ecd`
- `codicil-3.0.0rc17.tar.gz` sha256
  `f793f4a9791dd5a1830ac704c13b58cd36ba4fdfc38b9cb00c625d50c8ae886b`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc17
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
`3.0.0rc17`; console scripts run; source inspection confirmed the #289
changes and RC16-carried changes are present in the installed package.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 112/112 green,
  including the new `tests/test_orphan_windows_289.py` (3 tests:
  free retiring the orphan and lifting its drains with same-lease
  reopen through the queue, queued ticket acquiring clean with only
  its record listed, different-ticket orphan guard plus FIFO-respecting
  same-lease resume).
- Pre-fix, all 3 failed against `v3.0.0rc16` design (orphan record
  retained at free, queued ticket acquiring underneath it,
  different-ticket open succeeding under an orphan), reproducing the
  reported timeline.
- Existing resource-window (#267), window-drain (#276), fair-window
  (#277), queue wake-up (#284), drain gate (#285), gate/window
  (#272-#274), device-lane (#210), and journal suites remain green
  unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc16` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc17-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

Behavior notes on upgrade:

- A lane currently carrying an orphan window record reconciles at its
  next verified `resource.free` (records retire, drains lift) or when
  the owning ticket resumes/closes it; other tickets' opens refuse
  with the orphan named until then.
- Replay note for operators comparing projections across the upgrade:
  derived `windows` state for pre-existing orphans clears at the next
  free; journal events themselves are unchanged.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.

## 6. Compatibility considerations

- Journal compatibility (RC16 → RC17): no new event types and no
  payload changes. Both changes are reducer/controller derivations
  over existing events. Replaying a pre-RC17 journal under RC17
  retires orphan records at `resource.free` points where RC16
  retained them; that derived-state difference is the defect being
  retired (no historical journal contained same-ticket duplicate
  window records, since the old controller rejected them whenever a
  holder was live, so the resume-replacement in the `window.open`
  reducer is replay-neutral for existing journals). Cumulative
  constraints from RC7-RC16 records apply unchanged.
- Semantics preserved: FIFO order, fairness gate, drain marking and
  lifting for normally closed windows, supervisor gates, and all
  RC7-RC16 guarantees are unchanged. A live holder's window record is
  never retired by free (its presence keeps the lane out of draining)
  and never resumes over.
- Python: same floor as RC16 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is the previous immutable tag `v3.0.0rc16` (`9da164a`),
installed the same way as §4.

- Direct rollback is supported: RC17 introduces no new event types or
  payload fields. Orphan records retired under RC17 stay retired
  under RC16 replay of the same journal (the retirements are derived
  at free points; no events need rewriting).
- Known rollback regression: orphan window records again survive
  `resource.free`, queued tickets again acquire underneath them, and
  same-lease resume is again refused as a duplicate (#289 returns).
  Prefer staying on RC17.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. #289 is carried and closed at this cut; #270 through #288 remain
closed. The upstream board has no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC17 into a project, editing project capacity, policy, or
service configuration, validating project workloads, or observing
project fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
