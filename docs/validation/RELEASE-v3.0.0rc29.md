# Codicil 3.0.0rc29

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc29`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc29`, release identity: tag `v3.0.0rc29` (annotated), source
  revision `ccbdfd86142bd83f708d19cbc85ca2104ba1d89c` on `main`
  (carrying drag-and-drop commit `956a6c8`, modal-editor commit
  `fa764af`, and light-theme fix `ccbdfd8` on top of the RC28 line).
- Immutable identities preserved: `v3.0.0`, `v3.0.0rc1` through
  `v3.0.0rc28`, `rc-3.0.0rc1`, `v0.9.0`, `v0.9.1`, and `v2-final` are
  unchanged and were not moved or re-tagged. (The local `v3.0.0rc29` tag
  was created, moved once to include the light-theme fix, and only then
  pushed for the first time; no published tag has ever been moved.)
- Carries on top of `v3.0.0rc28`:
  - Pointer drag-and-drop for backlog cards (maintainer-requested):
    press and move past a small threshold, or into another card, starts
    a drag; the drop index follows the pointer midpoint of the card
    under it; release commits a `to:<index>` board move and renumbers
    priorities. A plain click still opens the editor, presses on the
    actions row still belong to the buttons, and dragging is disabled
    while a card's editor is open. Card pointer handlers preventDefault
    so Chromium does not take over with a native text-selection drag
    (`pointercancel`). The move endpoint accepts `dir: "to:<index>"`
    alongside `up`/`down`.
  - Centered modal editor (maintainer-requested): editing and ticket
    creation share one modal panel in the middle of the screen with
    larger Question and Acceptance areas; the create form is the same
    panel plus Ticket id and Title fields. Clicking the backdrop closes
    without saving. The inline card editor and in-page create panel are
    removed. Clicking anywhere on a card body opens its details in
    every column (previously only the backlog column, and only via the
    Edit button elsewhere).
  - Light-theme fix (maintainer-reported): theme variables were defined
    on the shell div while the page background and base text color are
    computed on `body` above it, so light mode kept the dark page
    background, card titles inherited near-white text, and the ghost
    theme toggle showed dark text on the dark header. The toggle now
    also sets `data-theme` on the document root, and the shell carries
    its own themed background and text color.
  - All RC28 board behavior (search, dependency chips, struck-through
    done dependencies, labels, ticket creation API, column caps,
    arrangement buttons, hold/resume, auto-refresh) is unchanged.
- Platform neutrality: browser interaction and theming over generic
  board state. All RC28 and earlier guarantees are unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc29`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc29-py3-none-any.whl` sha256
  `164dd48134c059b2ac1c61d92230b7e77b2b1af0f335af03efb36dd01a77742c`
- `codicil-3.0.0rc29.tar.gz` sha256
  `42e56049d5a0ad71335c75a5330d9c599981bff333dfc39da4d8983ee8251d42`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc29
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
`3.0.0rc29`.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 118/119 files green in the
  recorded run (see disclosure below), including the extended
  `tests/test_web_board_api.py` (`to:<index>` moves in both directions
  and invalid-index refusal).
- Browser verification: the built site was driven in headless Chromium
  via Playwright with real mouse events against a disposable project:
  whole-card click opens the modal in the backlog and Done columns
  without reordering; drags up and down commit through the API; Edit,
  Close, and move buttons still work; backdrop click closes without
  saving; the modal creates a ticket end to end; and light mode reports
  a light shell background with dark card titles and a readable theme
  toggle (computed styles asserted in the browser).
- Web build verification: `blood check` clean on the island package;
  island WASM and static site rebuilt successfully.
- Disclosure: the one recorded failure, `test_validation_sustained`
  (rotation timing), flaked under host load ~10 and passes standalone
  immediately after (one retry needed at that load). This cut touches
  only web display/interaction code and the board move endpoint; the
  sustained path is unchanged.

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc28` (or any earlier tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`) and the web server if running.
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc29-py3-none-any.whl` (or build from
   the tag per §2).
3. Optionally rebuild the web site per `web/README.md`, then restart the
   runner and web server. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.

## 6. Compatibility considerations

- Journal compatibility (RC28 → RC29): no new event types, no payload
  changes, no reducer changes. The board move endpoint gains a
  `to:<index>` direction form over the existing priority renumbering;
  backlog arrangement by older clients is unchanged. Cumulative
  constraints from RC7-RC28 records apply unchanged.
- Semantics preserved: grouping, priority arrangement, amend/hold/
  resume, search, labels, dependency display, ticket creation,
  auto-refresh, and all RC28 guarantees are unchanged.
- Python: same floor as RC28 (3.14 tested; stdlib-only runtime). The
  Blood toolchain (0.0.28) is needed only to rebuild the web site.

## 7. Rollback procedure

Rollback target is `v3.0.0rc28` (`110a5c3`), installed the same way as §4.

- Direct rollback is supported: RC29 introduces no new event types or
  payload fields. Stop the RC29 web server before rolling back the
  package it imports from.
- Known rollback regression: drag-and-drop, the modal editor,
  whole-card click outside the backlog, and the light-theme fix
  disappear (RC28 board returns). Prefer staying on RC29.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. This cut carries the maintainer-requested drag-and-drop, modal
editor, whole-card click, and light-theme fix (no upstream ticket
number). The upstream board has no other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC29 into a project, editing project capacity, policy, or
service configuration, running the web server against a live project,
validating project workloads, or observing project fleet progress.
Those are the project operations owner's responsibilities and should be
coordinated separately.
