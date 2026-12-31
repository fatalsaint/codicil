# Codicil 3.0.0rc27

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc27`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc27`, release identity: tag `v3.0.0rc27` (annotated), source
  revision `b76f08b704f7cc37e8462b1b63c4f1eb1ea82809` on `main`
  (carrying web board commit `7e58d0a` on top of the RC26 line).
- Immutable identities preserved: `v3.0.0`, `v3.0.0rc1` through
  `v3.0.0rc26`, `rc-3.0.0rc1`, `v0.9.0`, `v0.9.1`, and `v2-final` are
  unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc26`:
  - Web board search and dependency refinements (maintainer-requested):
    a header search box filters cards as you type across ticket id, title,
    question, objective, and labels; a dependency whose status is `done`
    renders struck through in the `depends on:` list (the board payload
    now carries each dependency as an id/status pair); selecting a
    dependency or dependent chip reveals the target card past the
    10-card column cap, clears a search that would exclude it, opens its
    inline editor, and scrolls the card into view.
  - Ticket labels (maintainer-requested): free-form labels stored in the
    ticket contract outside the digest and core projections, so a
    label-only amendment changes no contract identity and invalidates no
    claim, qualification, or verdict (the `labels` key is absent when
    empty). Set at creation or by amendment through the controller, the
    CLI (`--label`, repeatable, comma-splitting; `--label ''` clears on
    amend), and the board API (list or comma-separated string). Cards
    show labels as chips that filter the board by that label, and the
    inline editor gains a Labels field. All RC26 board behavior
    (grouping, inline editor, column caps, arrangement, hold/resume,
    auto-refresh) is unchanged.
- Platform neutrality: labels and search are generic journal/board
  metadata with no project-specific semantics. All RC26 and earlier
  guarantees are unchanged apart from the additive label surface.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc27`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc27-py3-none-any.whl` sha256
  `054132e4a8378d8a80cd48e3bfd65e78f77716ffe742536ef3da8fb3f09badd4`
- `codicil-3.0.0rc27.tar.gz` sha256
  `c1a40a211d595f8a3dc6b45b981b552a36abc6b239963c24d1e1eaf49873dbf5`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc27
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
`3.0.0rc27`.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 119/119 green on a single
  recorded run, including the extended `tests/test_web_board_api.py`
  (label payloads, label amendment and clearing through the API with the
  contract digest unchanged, invalid-label refusal, and done-dependency
  status).
- Web build verification: `blood check` clean on the island package;
  island WASM and static site rebuilt successfully; end-to-end smoke
  against the real built site served the board and API correctly, and a
  CLI smoke covered `--label` on ticket add and amend.
- Existing suites remain green (label support is additive: an optional
  contract key outside the identity projections, plus CLI/API/board
  surface).

## 4. Upgrade procedure (generic)

Upgrading from `3.0.0rc26` (or any earlier tag) requires no journal
migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`) and the web server if running.
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc27-py3-none-any.whl` (or build from
   the tag per §2).
3. Optionally rebuild the web site per `web/README.md`, then restart the
   runner and web server. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics. The
only new surface is optional: the `--label` CLI flag and the `labels`
board API field.

## 6. Compatibility considerations

- Journal compatibility (RC26 → RC27): no new event types and no reducer
  changes. `ticket.add`/`ticket.amend` contract payloads gain an optional
  `labels` key, written only when labels are set; the digest and core
  projections ignore it, so unlabeled tickets keep byte-identical
  identities and labeled contracts replay unchanged on RC26 readers
  (labels are simply not surfaced there). Board API payloads gain
  additive `labels`, and each `deps` entry changes from a plain id string
  to an id/status pair. Cumulative constraints from RC7-RC26 records
  apply unchanged.
- Semantics preserved: grouping, priority arrangement, amend/hold/
  resume, auto-refresh, contract identity, and all RC26 guarantees are
  unchanged; a label-only amendment is metadata-only.
- Python: same floor as RC26 (3.14 tested; stdlib-only runtime). The
  Blood toolchain (0.0.28) is needed only to rebuild the web site.

## 7. Rollback procedure

Rollback target is `v3.0.0rc26` (`f06dea9`), installed the same way as §4.

- Direct rollback is supported: RC27 introduces no new event types, and
  the optional `labels` contract key is ignored by RC26 digest/core
  projections and stored contract bodies, so labeled journals replay on
  RC26. Stop the RC27 web server before rolling back the package it
  imports from.
- Known rollback regression: header search, struck-through done
  dependencies, dependency scroll-to-card, and labels disappear (RC26
  board returns; labeled tickets replay with their labels inert). Prefer
  staying on RC27.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. This cut carries the maintainer-requested web board refinements and
label support (no upstream ticket number). The upstream board has no
other open issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC27 into a project, editing project capacity, policy, or
service configuration, running the web server against a live project,
validating project workloads, or observing project fleet progress.
Those are the project operations owner's responsibilities and should be
coordinated separately.
