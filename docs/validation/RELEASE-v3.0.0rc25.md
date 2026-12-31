# Codicil 3.0.0rc25

Release candidate record. This document is the authoritative identity and
upgrade reference for `3.0.0rc25`. Release delivery ends here: deployment into
any project fleet, project capacity or policy changes, and project workload
validation belong to that project's operations owner, not to this repository.

## 1. Release identity

- Version `3.0.0rc25`, release identity: tag `v3.0.0rc25` (annotated), source
  revision `0bf9ec263c0a418f2a38d4d732fac18d03cfb0e1` on `main`
  (carrying web board commits `1377c04` and `63625af` on top of the RC24
  line).
- Immutable identities preserved: `v3.0.0`, `v3.0.0rc1` through
  `v3.0.0rc24`, `rc-3.0.0rc1`, `v0.9.0`, `v0.9.1`, and `v2-final` are
  unchanged and were not moved or re-tagged.
- Carries on top of `v3.0.0rc24`:
  - Web board (`web/`): a dark-first kanban interface built with Blood
    (`anomalyco/blood`) and blood-web (`anomalyco/blood-web`, pinned by
    commit in both package locks). Columns are Backlog (proposed,
    priority order), In flight, In review, and Done. Backlog cards
    arrange top-to-bottom with move buttons that renumber persisted
    priorities server-side; clicking a card opens an editor for its
    question and acceptance text (saved through the normal maintainer
    amend transact); hold/resume round-trips the existing verbs. The
    board auto-refreshes every 15 seconds plus after every own
    mutation, so agent claim/submit/verdict movement appears without
    manual reload. The island is a zero-import WASM module; the API
    server (`web/server.py`) is stdlib-only and binds localhost by
    default with no authentication (local operator tool).
  - No control-plane behavior change: ticket grouping is a read-side
    projection of journal state; every mutation goes through the same
    validated transacts as the CLI.
- Platform neutrality: the web layer is generic over Codicil journal
  state and capacity configuration. No project, provider, model, or
  device-type assumptions. All RC24 and 3.0.0 behavior is otherwise
  unchanged.

## 2. Artifacts

Built from the tagged tree (`git checkout v3.0.0rc25`); `dist/` is gitignored,
so these checksums are the authoritative record:

- `codicil-3.0.0rc25-py3-none-any.whl` sha256
  `7e5b3db5d967d7121110c3ef9cd4c431afb3d2c0ddfb6a84e37ec9f78523cded`
- `codicil-3.0.0rc25.tar.gz` sha256
  `b20d935c09b9b3b1559ab366e6cb0e6c1005571c1f36e25471508127819ac6ef`

Reproducible build:

```sh
git clone https://gitea.linuxniche.com/FatalSaint/codicil.git
cd codicil && git checkout v3.0.0rc25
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

Package verification performed on the installed wheel: version metadata
`3.0.0rc25`; console scripts run.

## 3. Regression evidence

- Full deterministic suite at the tagged tree: 119/119 green on the
  recorded rerun, including the new `tests/test_web_board_api.py`
  (board grouping,
  backlog move persistence, amend, hold/resume over real HTTP against
  a disposable project; static serving stub).
- Web build verification: `blood check` clean on the island package;
  island WASM and static site build successfully (Tier 2 island,
  boot JS ~32KB, WASM ~203KB raw); end-to-end smoke served the built
  site and moved tickets through the API.
- Existing suites remain green unchanged (the web layer adds no
  control-plane paths).
- Disclosure: the first tagged-tree run under host load ~21 flaked
  only in `test_validation_sustained` (rotation timing; host load was
  inflated by orphaned grep processes, since killed by the operator).
  It passes standalone repeatedly, and the recorded rerun above is
  fully green.

## 4. Upgrade procedure (generic)

Upgrading requires no journal migration and no configuration change:

1. Stop the project's runner (`codic runner stop`, or stop the foreground
   `codic run`).
2. Install the new package in the runner's environment:
   `pip install --upgrade codicil-3.0.0rc25-py3-none-any.whl` (or build from
   the tag per §2).
3. Restart the runner. The journal replays unchanged.
4. Verify: `codic doctor` reports healthy, and `codic runner status`
   shows a fresh `last_tick`.
5. Optional web board: build the site per `web/README.md` and run
   `python3 web/server.py --codic .codic`.

## 5. Configuration requirements

No new required keys, no changed defaults, no changed key semantics.
The web server is a separate local process (localhost bind, no
authentication); it is not required for runner operation.

## 6. Compatibility considerations

- Journal compatibility (RC24 → RC25): no new event types, no payload
  changes, no reducer changes. Web mutations journal the same events
  as the equivalent CLI verbs (`ticket.priority`, `ticket.amend`,
  `ticket.hold`, `ticket.resume`). Cumulative constraints from
  RC7-RC24 records apply unchanged.
- Semantics preserved: all RC24/3.0.0 guarantees are unchanged; the
  priorites renumbering on backlog moves uses the existing
  `set_priority` transact (priorities are prospective, never preempt
  active leases).
- Python: same floor as RC24 (3.14 tested; stdlib-only runtime). The
  Blood toolchain (0.0.28) is needed only to rebuild the web site.

## 7. Rollback procedure

Rollback target is `v3.0.0rc24` (`5391b99`), installed the same way as §4.

- Direct rollback is supported: RC25 introduces no new event types or
  payload fields. Stop the web server before or after rollback; it is
  a separate process.
- Known rollback regression: the web board is unavailable (the `web/`
  directory remains on disk but its API expects RC25+ server code for
  the move endpoint semantics; RC24 has no server). Prefer staying on
  RC25 if the board is in use.
- Always snapshot `.codic/state/events` (and `locks`, `intents`) before
  any version change, forward or back.

## 8. Known open items at this cut

None. This cut carries the web board increment (maintainer-directed,
no upstream ticket number). The upstream board has no other open
issues at tagging time.

## 9. Out of scope for this delivery

Deploying RC25 into a project, editing project capacity, policy, or
service configuration, running the web server against a live project,
validating project workloads, or observing project fleet progress.
Those are the project operations owner's responsibilities and should be
coordinated separately.
