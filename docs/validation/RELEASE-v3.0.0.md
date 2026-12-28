# Codicil 3.0.0

Stable release record. This document is the authoritative identity and
upgrade reference for `3.0.0`. It promotes the exact code line of
`v3.0.0rc21` (source `f2a98e3` plus its release record) to stable after
live running. Release delivery ends here: deployment into any project
fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this
repository.

## 1. Release identity

- Version `3.0.0`, release identity: tag `v3.0.0` (annotated), source
  revision `0f8a1aec18492b3db975957f5476debd005be454` on
  `phase5-policy-lifecycle`.
- Promotion basis: `v3.0.0rc21` (`f2a98e3`, record `fa483ca`) ran live
  for several days before the maintainer authorized promotion on
  2026-12-22. The only source diff from RC21 is the version string
  (`3.0.0rc21` → `3.0.0` in `pyproject.toml` and
  `lib/codic/__init__.py`); no behavior change.
- Immutable identities preserved: `rc-3.0.0rc1`, `v3.0.0rc2` through
  `v3.0.0rc21`, `v0.9.0`, `v0.9.1`, and `v2-final` are unchanged and
  were not moved or re-tagged.
- Carries the full V3 line through RC21: fair window scheduling (#277),
  recovery/re-verification (#278/#279), cancelled-ticket retirement
  (#280), window-wait submission protection (#281), plan reference
  validation (#282), runner liveness + escalation (#283), queue
  wake-up + drain-gate exclusions (#284), execution-window drain gate
  (#285), bounded outage pause + renewal gating (#286), own-window
  finalize deferral (#287), declared-mode scheduler retirement (#288),
  orphan window reconciliation (#289), replay drain reconstruction
  (#290), declared-mode advisory architect scoping (RC19), runner read
  prune and incremental replay (RC20), and scope-discovery prompts
  (RC21). Per-cut details remain in the RC records; this record covers
  only the promotion delta.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0-py3-none-any.whl` sha256
  `7387579feea0c1107e925e96833022c9a48e4a9444353b7e6a40eef07250b819`
- `codicil-3.0.0.tar.gz` sha256
  `6866ba74046823c1298748cb63d60679e2832705e334553241f9216da3afe23b`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0
python3 -m venv .venv && . .venv/bin/activate
pip install build
python -m build --wheel --sdist
sha256sum dist/*
```

Toolchain of the recorded build: Python 3.14.10, `build` 1.6.1 (isolated
build environment, rebuilt for this cut). As with prior cuts, archives
embed build timestamps, so a fresh build can differ in these digests;
they identify the recorded build, not the source tree.

Package verification performed on the installed wheel: version metadata
`3.0.0`; console scripts run (`codic --version` reports `3.0.0`).

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 115/115 green.
  The tree is code-identical to RC21 except version strings; the RC21
  tagged run recorded 115/115 (one load-timing flake in
  `test_validation_sustained` on its first run, disclosed in the RC21
  record).
- Live running: RC21 code ran in production fleets for several days
  prior to promotion, per the maintainer's promotion authorization.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc21` (or any earlier V3 tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

From RC21 the upgrade is version-metadata only; behavior is identical.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics
relative to RC21.

## 6. Compatibility considerations

- Journal compatibility (RC21 → 3.0.0): identical code except version
  strings; journals replay identically in both directions subject to
  the cumulative constraints recorded for RC7-RC21.
- Semantics preserved: everything in RC21 is unchanged.
- Python: same floor as RC21 (3.14 tested; stdlib-only runtime).

## 7. Rollback procedure

Rollback target is `v3.0.0rc21` (`f2a98e3`), installed the same way
as §4.

- Direct rollback is supported with no journal conversion: the trees
  differ only in version strings.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. The upstream board has no open issues at tagging time.

## 9. Out of scope for this delivery

Deploying 3.0.0 into a project, editing project capacity, policy, or
service configuration, validating project workloads, or observing
project fleet progress. Those are the project operations owner's
responsibilities and should be coordinated separately.
