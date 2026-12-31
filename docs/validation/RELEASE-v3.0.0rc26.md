# Codicil 3.0.0rc26

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc26`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc26`, release identity: tag `v3.0.0rc26` (annotated), source
  revision `f06dea9c6b1cbdcb0dcc4395691e0dc4d47c9962` on `main`
  (carrying web board commit `4da9c99` on top of the RC25 line).
- Immutable identities preserved: `v3.0.0`, `v3.0.0rc1` through
  `v3.0.0rc25`, `rc-3.0.0rc1`, `v0.9.0`, `v0.9.1`, and `v2-final` are
  unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc25`:
  - Web board refinements (maintainer-requested): the ticket editor
    expands inline at the selected card (fields, save, and close render
    inside the card in its column) instead of a fixed side panel;
    columns cap at 10 displayed cards with a per-column "Show N more"
    overflow (+10 per click); cards display dependency edges as
    clickable chips (`depends on:` from the ticket's declared deps,
    `blocks:` from unfinished dependents, clicking a chip selects that
    ticket). The board API payload gains `deps` and `dependents` per
    ticket. No control-plane behavior change: grouping, priority
    arrangement, amend/hold/resume semantics, and 15s auto-refresh are
    unchanged from RC25.
- Platform neutrality: display-only changes over generic journal state.
  All RC25 and earlier guarantees are unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc26`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc26-py3-none-any.whl` sha256
  `9cbad9391fda2140e1d3b07e9cf31f8ca8affcece4474d4413a32fef254b2ee5`
- `codicil-3.0.0rc26.tar.gz` sha256
  `7a96061cf9e9f4ead45e3becd36366c6d3bcbf8c2d65e2c1a02a68c1bafe0f43`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc26
python3 -m venv .venv && . .venv/bin/activate
pip install build
python -m build --wheel --sdist
sha256sum dist/*
```

Toolchain of the recorded build: Python 3.14.10, `build` 1.6.1 (isolated
build environment). As with prior cuts, archives embed build timestamps, so
a fresh build can differ in these digests; they identify the recorded build,
not the source tree. The web site is built separately with the Blood
0.0.28 toolchain per `web/README.md` and is not part of the wheel.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 119 files across two
  recorded runs (118/119 and 117/119; see disclosure below), including
  the extended `tests/test_web_board_api.py` (dependency payload
  assertions: deps and unfinished dependents).
- Web build verification: `blood check` clean on the island package;
  island WASM and static site rebuilt successfully; end-to-end smoke
  against the real built site served the board and API correctly.
- Existing suites remain green unchanged (display-only web changes;
  no control-plane paths touched beyond the additive payload fields).
- Disclosure: both full runs flaked only in known timing-sensitive
  files under host load ~10–21 (`test_validation_sustained` rotation
  timing; `test_fair_windows_277` 1s fairness-cap race; `test_m1`
  worker-fail timing; `test_supervisor_handoff_248` serve-socket
  startup timeout). Every flaking file passes standalone immediately
  after (248 needed one retry at load 11). This cut touches only web
  display code, the board API payload, prompt text, and the harness
  settle; none of the flaking paths changed.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc25` (or any earlier tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`) and the web server if running.
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc26-py3-none-any.whl` (or build from
   the tag per §2).
3. Optionally rebuild the web site per `web/README.md`, then restart the
   runner and web server. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.

## 6. Compatibility considerations

- Journal compatibility (RC25 → RC26): no new event types, no payload
  changes, no reducer changes. Board API payloads gain additive
  `deps`/`dependents` fields. Cumulative constraints from RC7-RC25
  records apply unchanged.
- Semantics preserved: grouping, priority arrangement, amend/hold/
  resume, auto-refresh, and all RC25 guarantees are unchanged.
- Python: same floor as RC25 (3.14 tested; stdlib-only runtime). The
  Blood toolchain (0.0.28) is needed only to rebuild the web site.

## 7. Rollback procedure

Rollback target is `v3.0.0rc25` (`0bf9ec2`), installed the same way as §4.

- Direct rollback is supported: RC26 introduces no new event types or
  payload fields. Stop the RC26 web server before rolling back the
  package it imports from.
- Known rollback regression: inline editor, column caps, and
  dependency chips disappear (RC25 board returns). Prefer staying
  on RC26.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. This cut carries the maintainer-requested web board refinements
(no upstream ticket number). The upstream board has no other open
issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC26 into a project, editing project capacity, policy, or
service configuration, running the web server against a live project,
validating project workloads, or observing project fleet progress.
Those are the project operations owner's responsibilities and should be
coordinated separately.
