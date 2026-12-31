# Codicil 3.0.0rc28

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc28`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc28`, release identity: tag `v3.0.0rc28` (annotated), source
  revision `110a5c38b49c52f01e605026de2460a6e83c1cf7` on `main`
  (carrying visible-labels commit `2269eb9` and ticket-creation commit
  `110a5c3` on top of the RC27 line).
- Immutable identities preserved: `v3.0.0`, `v3.0.0rc1` through
  `v3.0.0rc27`, `rc-3.0.0rc1`, `v0.9.0`, `v0.9.1`, and `v2-final` are
  unchanged and were not moved or re-tagged. (The local `v3.0.0rc28` tag
  was created, moved once to include ticket creation, and only then
  pushed for the first time; no published tag has ever been moved.)
- Carries on top of `v3.0.0rc27`:
  - Visible editor field labels (maintainer-reported): blood-web's
    `field` label argument renders only as an `aria-label` on the input,
    so the inline editor's Question and Acceptance boxes showed no
    visible caption. The editor now renders a real `<label>` element
    above each field (Question, Acceptance criteria, Labels), linked to
    its input with `for`/`id`.
  - Backlog ticket creation from the web UI (maintainer-requested): a
    "New ticket" header button opens a labelled create form (ticket id,
    title, question, acceptance criteria, labels) that posts to a new
    `POST /api/tickets` endpoint. The endpoint creates the ticket
    through the normal controller add transact as the maintainer actor
    (role defaults to `implementer`; files, deps, labels, and objective
    are optional) and returns the new ticket payload; the board then
    refreshes with the form closed. Validation failures surface in the
    board error banner and keep the form open.
  - All RC27 board behavior (search, dependency chips and scroll-to-card,
    struck-through done dependencies, labels, inline editor, column
    caps, arrangement, hold/resume, auto-refresh) is unchanged.
- Platform neutrality: display and generic ticket-creation surface over
  existing journal operations. All RC27 and earlier guarantees are
  unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc28`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc28-py3-none-any.whl` sha256
  `4bab74e8bc0092219eb940ed82f44243df52b40b9b608cafe68dd0c46f20117f`
- `codicil-3.0.0rc28.tar.gz` sha256
  `a53f4be5852ff9a6544242f207f0b02580eeb8937a6a4c869f7faabaf1aa3a96`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc28
python3 -m venv .venv && . .venv/bin/activate
pip install build
python -m build --wheel --sdist
sha256sum dist/*
```

Toolchain of the recorded build: Python 3.14.10, `build` 1.6.1 (isolated
build environment). As with prior cuts, archives embed build timestamps, so
a fresh build can differ in these digests; they identify the recorded build,
not the source tree. The web site is built separately with the Blood
0.0.28 toolchain per `web/README.md` and is not part of the wheel. The
recorded wheel was installed into a clean venv and reports version
`3.0.0rc28`.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 119/119 green on the
  recorded run, including the extended `tests/test_web_board_api.py`
  (ticket creation through `POST /api/tickets` with label normalization,
  duplicate-id and missing-field refusal, and invalid-label refusal).
- Web build verification: `blood check` clean on the island package;
  island WASM and static site rebuilt successfully.
- Existing suites remain green (additive web surface only: one new API
  endpoint over the existing add transact, and island UI changes).

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc27` (or any earlier tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`) and the web server if running.
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc28-py3-none-any.whl` (or build from
   the tag per §2).
3. Optionally rebuild the web site per `web/README.md`, then restart the
   runner and web server. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.

## 6. Compatibility considerations

- Journal compatibility (RC27 → RC28): no new event types, no payload
  changes, no reducer changes. Tickets created from the web UI journal
  through the existing `ticket.add` transact. Board API payloads are
  unchanged from RC27; the only API addition is `POST /api/tickets`.
  Cumulative constraints from RC7-RC27 records apply unchanged.
- Semantics preserved: grouping, priority arrangement, amend/hold/
  resume, search, labels, dependency display, auto-refresh, and all
  RC27 guarantees are unchanged.
- Python: same floor as RC27 (3.14 tested; stdlib-only runtime). The
  Blood toolchain (0.0.28) is needed only to rebuild the web site.

## 7. Rollback procedure

Rollback target is `v3.0.0rc27` (`b76f08b`), installed the same way as §4.

- Direct rollback is supported: RC28 introduces no new event types or
  payload fields. Tickets created from the web UI are ordinary
  `ticket.add` journal entries and replay on RC27. Stop the RC28 web
  server before rolling back the package it imports from.
- Known rollback regression: visible editor labels and the New ticket
  creation form disappear (RC27 board returns). Prefer staying on RC28.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. This cut carries the maintainer-requested visible editor labels and
web ticket creation (no upstream ticket number). The upstream board has
no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC28 into a project, editing project capacity, policy, or
service configuration, running the web server against a live project,
validating project workloads, or observing project fleet progress.
Those are the project operations owner's responsibilities and should be
coordinated separately.
